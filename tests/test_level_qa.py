"""Unit and security tests for read-only offline BeamNG level, forest, asset, and DX12 log QA."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import struct
import zipfile
from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image
from pydantic import ValidationError

from beamng_mcp.config import Settings
from beamng_mcp.errors import NotFoundError, WorkspaceError
from beamng_mcp.level_qa_models import (
    ArtifactImageRef,
    LevelAssetLintRequest,
    LevelDx12LogAuditRequest,
    LevelForestContactAuditRequest,
    LevelStaticHandoffRequest,
    LevelTarget,
    LevelTerAuditRequest,
    LevelVisualABCompareRequest,
    NativeBookmarkPose,
    NativeCaptureBookmarksRequest,
    NativeVisualMotionAuditRequest,
)
from beamng_mcp.mcp_adapter import create_mcp_server
from beamng_mcp.native_models import NativeVector
from beamng_mcp.services.level_qa import LevelQAService
from beamng_mcp.services.level_static_handoff import LevelStaticHandoffService
from beamng_mcp.services.mods import ModWorkspace
from beamng_mcp.services.visual_qa import NativeVisualQAService, quat_from_look_at


def _encode_ter_v9(
    dem_m: np.ndarray,
    *,
    max_height_m: float = 100.0,
    origin_z_m: float = 40.0,
    materials: list[str] | None = None,
) -> bytes:
    size = int(dem_m.shape[0])
    scale = max_height_m / 65535.0
    u16 = np.clip(np.round((dem_m - origin_z_m) / scale), 0, 65535).astype("<u2")
    layers = np.zeros((size, size), dtype=np.uint8)
    mats = materials or ["grass", "gravel"]
    parts = [
        struct.pack("<BI", 9, size),
        u16.tobytes(),
        layers.tobytes(),
        struct.pack("<I", len(mats)),
    ]
    for m in mats:
        raw = m.encode("utf-8")
        parts.append(struct.pack("<B", len(raw)) + raw)
    return b"".join(parts)


def _write_synthetic_level_zip(
    zip_path: Path,
    *,
    dem_m: np.ndarray,
    road_nodes: list[list[float]],
    forest_items: list[dict[str, object]],
    extra_files: dict[str, bytes] | None = None,
    compress_media: bool = False,
) -> None:
    tb_line = json.dumps(
        {
            "class": "TerrainBlock",
            "name": "theTerrain",
            "terrainFile": "/levels/mini/mini.ter",
            "squareSize": 2.0,
            "maxHeight": 100.0,
            "position": [0.0, 0.0, 40.0],
        }
    )
    road_line = json.dumps(
        {
            "class": "DecalRoad",
            "name": "mini_main_trail",
            "material": "road_gravel",
            "drivability": 0.6,
            "nodes": road_nodes,
        }
    )
    house_line = json.dumps(
        {
            "class": "TSStatic",
            "name": "historic_house_01",
            "shapeName": "/levels/mini/art/house.dae",
            "position": [20.0, 20.0, 50.0],
        }
    )
    forest_txt = "\n".join(json.dumps(it) for it in forest_items) + "\n"
    ter_bytes = _encode_ter_v9(dem_m, max_height_m=100.0, origin_z_m=40.0)
    dae_ok = (
        b"<COLLADA><library_visual_scenes><visual_scene>"
        b'<node id="base00"><node id="Colmesh-1"/></node>'
        b"</visual_scene></library_visual_scenes></COLLADA>"
    )

    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("levels/mini/info.json", json.dumps({"title": "Mini"}))
        zf.writestr(
            "levels/mini/main/MissionGroup/items.level.json",
            f"{tb_line}\n{road_line}\n{house_line}\n",
        )
        zf.writestr("levels/mini/mini.ter", ter_bytes)
        zf.writestr("levels/mini/forest/mini.forest4.json", forest_txt)
        zf.writestr("levels/mini/art/house.dae", dae_ok)
        for rel, content in (extra_files or {}).items():
            comp = zipfile.ZIP_DEFLATED if compress_media else zipfile.ZIP_STORED
            zf.writestr(rel, content, compress_type=comp)


def test_level_ter_audit_detects_smooth_vs_spiky_and_hovering_roads(tmp_path: Path) -> None:
    settings = Settings(workspace={"root": tmp_path / "ws"})
    mods = ModWorkspace(settings.workspace)
    mods.ensure()
    qa = LevelQAService(settings, mods)

    size = 64
    xs = np.arange(size, dtype=np.float64) * 2.0
    _, yy = np.meshgrid(xs, xs)
    dem_smooth = 50.0 + 0.06 * yy
    nodes_smooth = [
        [64.0, float(y), float(50.0 + 0.06 * y), 5.0] for y in np.linspace(24.0, 100.0, 32)
    ]

    smooth_zip = mods.artifacts / "smooth_map.zip"
    _write_synthetic_level_zip(
        smooth_zip, dem_m=dem_smooth, road_nodes=nodes_smooth, forest_items=[]
    )

    res_ok = qa.audit_terrain_and_roads(
        LevelTerAuditRequest(target=LevelTarget(source="workspace_artifact", name="smooth_map.zip"))
    )
    assert res_ok.passed is True
    assert res_ok.ter_version == 9
    assert res_ok.size_x == 64
    assert res_ok.passing_roads_count == 1
    assert res_ok.protected_structures_count == 1

    # Add a 1.5m vertical spike + 4m hovering road spline
    dem_spiky = dem_smooth.copy()
    dem_spiky[30:33, 30:35] += 1.6
    nodes_hover = [
        [64.0, float(y), float(54.5 + 0.06 * y), 5.0] for y in np.linspace(24.0, 100.0, 32)
    ]
    spiky_zip = mods.artifacts / "spiky_map.zip"
    _write_synthetic_level_zip(spiky_zip, dem_m=dem_spiky, road_nodes=nodes_hover, forest_items=[])

    res_bad = qa.audit_terrain_and_roads(
        LevelTerAuditRequest(target=LevelTarget(source="workspace_artifact", name="spiky_map.zip"))
    )
    assert res_bad.passed is False
    assert res_bad.failing_roads_count == 1
    assert any("spike>" in c for c in res_bad.worst_roads[0].failing_checks)
    assert any("hover>" in c for c in res_bad.worst_roads[0].failing_checks)


def test_level_forest_contact_audit_drift_resnap_anti_tamper_and_tree_overlap(
    tmp_path: Path,
) -> None:
    settings = Settings(workspace={"root": tmp_path / "ws"})
    mods = ModWorkspace(settings.workspace)
    mods.ensure()
    qa = LevelQAService(settings, mods)

    dem_ref = np.full((32, 32), 50.0, dtype=np.float64)
    dem_cand = dem_ref.copy()
    dem_cand[14:18, 14:18] = 50.80  # +0.80m raise around (32, 32)
    nodes = [[16.0, float(y), 50.0, 4.0] for y in np.linspace(12.0, 50.0, 12)]

    ref_items = [
        {"type": "clast_01", "pos": [32.0, 32.0, 49.85]},  # buried -0.15m
        {"type": "spruce_tree_01", "pos": [48.0, 48.0, 50.0]},
    ]
    _write_synthetic_level_zip(
        mods.artifacts / "ref.zip", dem_m=dem_ref, road_nodes=nodes, forest_items=ref_items
    )
    _write_synthetic_level_zip(
        mods.artifacts / "drifted.zip", dem_m=dem_cand, road_nodes=nodes, forest_items=ref_items
    )
    res_drift = qa.audit_forest_contact(
        LevelForestContactAuditRequest(
            target=LevelTarget(source="workspace_artifact", name="drifted.zip"),
            reference=LevelTarget(source="workspace_artifact", name="ref.zip"),
        )
    )
    assert res_drift.passed is False
    assert res_drift.drifted_over_tol == 1
    assert abs(res_drift.max_residual_drift_m - 0.80) < 0.02

    # Relative-offset resnap passes cleanly
    fixed_items = [
        {"type": "clast_01", "pos": [32.0, 32.0, 50.65]},
        {"type": "spruce_tree_01", "pos": [48.0, 48.0, 50.0]},
    ]
    _write_synthetic_level_zip(
        mods.artifacts / "fixed.zip", dem_m=dem_cand, road_nodes=nodes, forest_items=fixed_items
    )
    res_ok = qa.audit_forest_contact(
        LevelForestContactAuditRequest(
            target=LevelTarget(source="workspace_artifact", name="fixed.zip"),
            reference=LevelTarget(source="workspace_artifact", name="ref.zip"),
        )
    )
    assert res_ok.passed is True
    assert res_ok.drifted_over_tol == 0
    assert res_ok.structure_tree_overlap_count == 0

    # Tree placed straight inside historic_house_01 at (20, 20) + deleted item triggers flags
    bad_items = [{"type": "aspen_tree_a", "pos": [20.5, 20.5, 50.0]}]
    _write_synthetic_level_zip(
        mods.artifacts / "tampered.zip", dem_m=dem_cand, road_nodes=nodes, forest_items=bad_items
    )
    res_tamper = qa.audit_forest_contact(
        LevelForestContactAuditRequest(
            target=LevelTarget(source="workspace_artifact", name="tampered.zip"),
            reference=LevelTarget(source="workspace_artifact", name="ref.zip"),
        )
    )
    assert res_tamper.passed is False
    assert res_tamper.structure_tree_overlap_count == 1
    assert any("forest_item_count_mismatch" in flag for flag in res_tamper.integrity_flags)


def test_level_asset_lint_catches_beamng_traps_and_protects_autoload_dirs(tmp_path: Path) -> None:
    settings = Settings(workspace={"root": tmp_path / "ws"})
    mods = ModWorkspace(settings.workspace)
    mods.ensure()
    qa = LevelQAService(settings, mods)

    dem = np.full((32, 32), 50.0, dtype=np.float64)
    nodes = [[16.0, float(y), 50.0, 4.0] for y in np.linspace(12.0, 50.0, 12)]
    mats = {
        "metal_roof_bad": {
            "name": "metal_roof_bad",
            "doubleSided": True,
            "Stages": [{"colorMap": "/levels/mini/art/missing_tex.dds"}],
        },
        "spruce_leaves_bad": {
            "name": "spruce_leaves_bad",
            "dynamicCubemap": True,
            "Stages": [{"colorMap": "/levels/mini/art/leaf.png", "specular": [0.9, 0.9, 0.9, 1.0]}],
        },
        "historic_house_01": {
            "name": "historic_house_01",
            "Stages": [{"colorMap": "/levels/mini/art/leaf.png"}],
        },
    }
    extra = {
        "levels/mini/art/main.materials.json": json.dumps(mats).encode("utf-8"),
        "levels/mini/art/leaf.png": b"\x89PNG\r\n\x1a\n" + b"0" * 64,
        "levels/mini/art/sounds/falls.ogg": b"OggS" + b"0" * 32,
        "levels/mini/groundModels/alpine.json": b'{"grip": 1.0}',
        "levels/mini/art/lua_kit/prop01.cdae": b"CDAE",
        "levels/mini/art/orphan_bloat/dead.dds": b"DDS " + b"0" * 1024,
        "levels/mini/art/no_colmesh.dae": (
            b"<COLLADA><library_visual_scenes><visual_scene>"
            b'<node id="mesh_only"/></visual_scene></library_visual_scenes></COLLADA>'
        ),
        "lua/ge/extensions/mini.lua": b'local p = "/levels/mini/art/lua_kit/"\n',
    }
    _write_synthetic_level_zip(
        mods.artifacts / "lint_case.zip",
        dem_m=dem,
        road_nodes=nodes,
        forest_items=[],
        extra_files=extra,
        compress_media=True,
    )
    res = qa.audit_level_assets(
        LevelAssetLintRequest(
            target=LevelTarget(source="workspace_artifact", name="lint_case.zip"),
            include_prune_estimate=True,
        )
    )
    assert res.passed is False
    assert res.zip_compression_ok is False
    assert res.missing_refs_count == 1
    assert res.roof_doublesided_count == 1
    assert res.raw_png_material_count == 1
    assert res.foliage_shimmer_count >= 2
    assert res.sim_name_collision_count == 1
    assert res.missing_lod_or_colmesh_dae_count == 1
    # Only dead.dds + no_colmesh.dae are unreferenced; autoload & lua_kit dirs are protected.
    assert res.unreferenced_files_count == 2


def test_level_dx12_log_audit_splits_pre_shutdown_vs_post_onexit_teardown(tmp_path: Path) -> None:
    user_dir = tmp_path / "beamng_user"
    user_dir.mkdir()
    clean_log = user_dir / "beamng.log"
    clean_log.write_text(
        "\n".join(
            [
                "0.100|I|init|Starting BeamNG",
                "4.200|I|mem|partData 3.45 GB",
                "120.500|I|quit|TOTAL onExit()",
                "120.510|E|d3d12ma| UNFREED ALLOCATION 4096 B Name: D3D12MA_Empty",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    settings = Settings(workspace={"root": tmp_path / "ws"}, beamng={"user": user_dir})
    mods = ModWorkspace(settings.workspace)
    mods.ensure()
    qa = LevelQAService(settings, mods)

    res_clean = qa.audit_dx12_log(LevelDx12LogAuditRequest())
    assert res_clean.passed is True
    assert res_clean.on_exit_line == 3
    assert res_clean.pre_shutdown_error_total == 0
    assert res_clean.post_exit_d3d12ma_empty_count == 1
    assert res_clean.part_data_peak_gb == 3.45

    res_strict = qa.audit_dx12_log(LevelDx12LogAuditRequest(allow_post_onexit_d3d12ma_empty=False))
    assert res_strict.passed is False

    bad_log = user_dir / "bad.log"
    bad_log.write_text(
        "\n".join(
            [
                "1.000|W|col|Performance: Mesh is using visible collision: rock.cdae",
                "2.000|E|d3d12|DXGI_ERROR_DEVICE_HUNG 0x887a0006",
                "3.000|E|texture|Failed loading foo.dds",
                "4.000|I|quit|TOTAL onExit()",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    res_bad = qa.audit_dx12_log(LevelDx12LogAuditRequest(log_name="bad.log"))
    assert res_bad.passed is False
    assert res_bad.visible_mesh_collision_warnings == 1
    assert res_bad.pre_shutdown_counters.d3d12_device_removed_or_hung == 1
    assert res_bad.pre_shutdown_counters.texture_load_errors == 1


def test_level_qa_target_security_boundaries(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        LevelTarget(source="installed_mod_zip", name="../escape.zip")
    with pytest.raises(ValidationError):
        LevelTarget(source="installed_mod_zip", name="not_a_zip.txt")
    with pytest.raises(ValidationError):
        LevelTarget(source="audit_root", name=r"C:\Windows\System32\drivers")
    with pytest.raises(ValidationError):
        LevelDx12LogAuditRequest(log_name="../secret.log")

    settings = Settings(workspace={"root": tmp_path / "ws"})
    mods = ModWorkspace(settings.workspace)
    mods.ensure()
    qa = LevelQAService(settings, mods)

    with pytest.raises(WorkspaceError):
        qa.audit_level_assets(
            LevelAssetLintRequest(target=LevelTarget(source="audit_root", name="anything.zip"))
        )
    with pytest.raises(NotFoundError):
        qa.audit_level_assets(
            LevelAssetLintRequest(
                target=LevelTarget(source="workspace_artifact", name="missing.zip")
            )
        )


@pytest.mark.asyncio
async def test_mcp_client_can_read_level_realism_contract_and_call_level_asset_lint(
    tmp_path: Path,
) -> None:
    settings = Settings(workspace={"root": tmp_path / "workspace"})
    mcp, runtime = create_mcp_server(settings)
    runtime.mods.ensure()
    dem = np.full((32, 32), 50.0, dtype=np.float64)
    nodes = [[16.0, float(y), 50.0, 4.0] for y in np.linspace(12.0, 50.0, 12)]
    _write_synthetic_level_zip(
        runtime.mods.artifacts / "clean_level.zip",
        dem_m=dem,
        road_nodes=nodes,
        forest_items=[],
    )

    async with create_connected_server_and_client_session(
        mcp, read_timeout_seconds=timedelta(seconds=5)
    ) as session:
        contract = await session.read_resource("beamng://contracts/level-realism/v1")
        payload = json.loads(contract.contents[0].text)
        assert payload["schema"] == "beamng-level-realism-contract-v1"
        assert len(payload["visual_critic_pillars"]) == 6

        result = await session.call_tool(
            "level_asset_lint",
            {
                "request": {
                    "target": {"source": "workspace_artifact", "name": "clean_level.zip"},
                    "include_prune_estimate": True,
                }
            },
        )
        assert result.isError is False
        assert result.structuredContent is not None
        assert result.structuredContent["passed"] is True
        assert result.structuredContent["zip_compression_ok"] is True

        static_res = await session.read_resource("beamng://authoring/level-static/v1")
        static_payload = json.loads(static_res.contents[0].text)
        assert static_payload["schema"] == "beamng-level-static-contract-v1"
        assert static_payload["handoff_schema"] == "beamng-level-static-handoff-v1"

        handoff = await session.call_tool(
            "level_static_handoff_create",
            {
                "request": {
                    "mod_name": "alpine_pass",
                    "level_name": "alpine_pass",
                    "asset_name": "powerhouse_01",
                    "category": "architecture",
                    "object_names": ["base00", "powerhouse_a500", "Colmesh-1", "nulldetail50"],
                    "source_license": "CC0-1.0",
                }
            },
        )
        assert handoff.isError is False
        assert handoff.structuredContent is not None
        assert handoff.structuredContent["schema_version"] == "beamng-level-static-handoff-v1"
    await runtime.shutdown()


def _png_b64(arr: np.ndarray) -> str:
    buf = io.BytesIO()
    Image.fromarray(arr.astype(np.uint8), mode="RGB").save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class _FakeNativeClient:
    """In-memory mock of NativeMCPClient for deterministic visual QA tests."""

    def __init__(self, frames_b64: list[str], *, pending_once: bool = False) -> None:
        self._frames = list(frames_b64)
        self._idx = 0
        self._pending_once = pending_once
        self.calls: list[str] = []

    async def inspect(self, request: object) -> dict[str, object]:
        action = getattr(request, "action", "")
        self.calls.append(f"inspect:{action}")
        if action == "get_time_of_day":
            return {"source": "beamng-game", "action": action, "data": {"time": 0.5, "play": True}}
        return {"source": "beamng-game", "action": action, "data": {}}

    async def call(self, request: object) -> list[dict[str, object]]:
        action = getattr(request, "action", "")
        self.calls.append(f"call:{action}")
        return [{"type": "text", "text": "ok"}]

    async def screenshot(self, scale: float) -> list[dict[str, object]]:
        self.calls.append(f"screenshot:{scale}")
        if self._pending_once:
            self._pending_once = False
            return [{"type": "text", "text": "pending"}]
        data = self._frames[min(self._idx, len(self._frames) - 1)]
        self._idx += 1
        return [{"type": "image", "mimeType": "image/png", "data": data}]


def test_quat_from_look_at_is_unit_and_valid() -> None:
    q = quat_from_look_at(
        NativeVector(x=10.0, y=20.0, z=5.0),
        NativeVector(x=25.0, y=45.0, z=2.0),
    )
    mag = q.x**2 + q.y**2 + q.z**2 + q.w**2
    assert abs(mag - 1.0) < 1e-4


@pytest.mark.asyncio
async def test_native_capture_bookmarks_and_motion_audits(tmp_path: Path) -> None:
    settings = Settings(workspace={"root": tmp_path / "ws"})
    mods = ModWorkspace(settings.workspace)
    mods.ensure()

    # 1. Dual-TOD bookmark capture with pending poll retry + UI & TOD restoration
    rng = np.random.default_rng(19)
    calm_frame = rng.integers(70, 150, size=(96, 128, 3), dtype=np.uint8)
    blown_frame = np.full((96, 128, 3), 252, dtype=np.uint8)
    fake_bm = _FakeNativeClient([_png_b64(calm_frame), _png_b64(blown_frame)], pending_once=True)
    vqa_bm = NativeVisualQAService(settings, fake_bm, mods)  # type: ignore[arg-type]

    bm_res = await vqa_bm.capture_bookmarks(
        NativeCaptureBookmarksRequest(
            bookmarks=[
                NativeBookmarkPose(
                    id="site1_hairpin",
                    pos=NativeVector(x=100.0, y=200.0, z=50.0),
                    look_at=NativeVector(x=120.0, y=210.0, z=48.0),
                )
            ],
            tod_values=[0.995, 0.795],
            settle_ms=0,
        )
    )
    assert bm_res.frames_captured == 2
    assert bm_res.flagged_frames_count == 1
    assert bm_res.contact_sheet_path is not None
    assert await asyncio.to_thread(Path(bm_res.contact_sheet_path).exists)
    assert fake_bm.calls[-2:] == ["call:toggle_ui", "call:set_time_of_day"]

    # 2. Static-camera shimmer: calm PASS_CALM vs flickering FAIL_SHIMMER
    fake_calm = _FakeNativeClient([_png_b64(calm_frame)] * 5)
    vqa_calm = NativeVisualQAService(settings, fake_calm, mods)  # type: ignore[arg-type]
    pose = NativeBookmarkPose(
        id="switchbacks",
        pos=NativeVector(x=1247.0, y=-84.0, z=682.0),
        look_at=NativeVector(x=-3000.0, y=1800.0, z=200.0),
    )
    calm_res = await vqa_calm.visual_motion_audit(
        NativeVisualMotionAuditRequest(mode="shimmer", pose=pose, frame_count=5, interval_ms=20)
    )
    assert calm_res.passed is True and calm_res.verdict == "PASS_CALM"

    flick_a = calm_frame.copy()
    flick_b = np.clip(calm_frame.astype(np.int16) + 60, 0, 255).astype(np.uint8)
    fake_flick = _FakeNativeClient(
        [
            _png_b64(flick_a),
            _png_b64(flick_b),
            _png_b64(flick_a),
            _png_b64(flick_b),
            _png_b64(flick_a),
        ]
    )
    vqa_flick = NativeVisualQAService(settings, fake_flick, mods)  # type: ignore[arg-type]
    flick_res = await vqa_flick.visual_motion_audit(
        NativeVisualMotionAuditRequest(mode="shimmer", pose=pose, frame_count=5, interval_ms=20)
    )
    assert flick_res.passed is False and flick_res.verdict == "FAIL_SHIMMER"

    # 3. Waterfall optical-flow direction: downward PASS_DOWNHILL vs upward FAIL_UPHILL_FLOW
    base_tex = rng.integers(40, 220, size=(128, 128, 3), dtype=np.uint8)
    down_frames = [_png_b64(np.roll(base_tex, shift=i * 4, axis=0)) for i in range(5)]
    up_frames = [_png_b64(np.roll(base_tex, shift=-i * 4, axis=0)) for i in range(5)]

    vqa_down = NativeVisualQAService(settings, _FakeNativeClient(down_frames), mods)  # type: ignore[arg-type]
    down_res = await vqa_down.visual_motion_audit(
        NativeVisualMotionAuditRequest(
            mode="waterfall_flow", pose=pose, frame_count=5, interval_ms=20
        )
    )
    assert down_res.passed is True and down_res.verdict == "PASS_DOWNHILL"
    assert (down_res.downward_fraction or 0.0) >= 0.70

    vqa_up = NativeVisualQAService(settings, _FakeNativeClient(up_frames), mods)  # type: ignore[arg-type]
    up_res = await vqa_up.visual_motion_audit(
        NativeVisualMotionAuditRequest(
            mode="waterfall_flow", pose=pose, frame_count=5, interval_ms=20
        )
    )
    assert up_res.passed is False and up_res.verdict == "FAIL_UPHILL_FLOW"


def test_level_visual_ab_compare_ssim_html_wipe_and_blind_key(tmp_path: Path) -> None:
    settings = Settings(workspace={"root": tmp_path / "ws"})
    mods = ModWorkspace(settings.workspace)
    mods.ensure()
    vqa = NativeVisualQAService(settings, _FakeNativeClient([]), mods)  # type: ignore[arg-type]

    rng = np.random.default_rng(7)
    arr_b = rng.integers(50, 170, size=(120, 160, 3), dtype=np.uint8)
    arr_a = arr_b.copy()
    arr_a[20:80, 30:120, :] = np.clip(arr_a[20:80, 30:120, :].astype(np.int16) + 35, 0, 255).astype(
        np.uint8
    )
    p_b = mods.artifacts / "before.png"
    p_a = mods.artifacts / "after.png"
    Image.fromarray(arr_b).save(p_b)
    Image.fromarray(arr_a).save(p_a)

    res = vqa.visual_ab_compare(
        LevelVisualABCompareRequest(
            before=ArtifactImageRef(rel_path="before.png"),
            after=ArtifactImageRef(rel_path="after.png"),
            case_id="hairpin_01",
            blind=True,
            seed=99,
        )
    )
    assert 0.0 < res.ssim < 0.99
    assert Path(res.side_by_side_path).exists()
    assert res.html_review_path is not None and Path(res.html_review_path).exists()
    assert res.sealed_key_path is not None
    key_doc = json.loads(Path(res.sealed_key_path).read_text(encoding="utf-8"))
    assert set(key_doc["mapping"]["hairpin_01"].values()) == {"before", "after"}


def test_level_static_handoff_validates_good_and_rejects_bad_tsstatic(tmp_path: Path) -> None:
    settings = Settings(workspace={"root": tmp_path / "ws"})
    mods = ModWorkspace(settings.workspace)
    mods.ensure()
    svc = LevelStaticHandoffService(mods)

    handoff = svc.create_handoff(
        LevelStaticHandoffRequest(
            mod_name="black_bear_pass",
            level_name="black_bear_pass",
            asset_name="rock_cliff_01",
            category="rock",
            object_names=["base00", "rock_cliff_a500", "Colmesh-1", "nulldetail50"],
            source_license="CC0-1.0",
        )
    )
    dae_good = (
        b"<COLLADA><library_visual_scenes><visual_scene>"
        b'<node id="base00"><node id="rock_cliff_a500"/>'
        b'<node id="Colmesh-1"/><node id="nulldetail50"/></node>'
        b"</visual_scene></library_visual_scenes></COLLADA>"
    )
    Path(handoff.visual_path).write_bytes(dae_good)
    good_manifest = {
        "schema": "beamng-level-static-handoff-v1",
        "asset_name": "rock_cliff_01",
        "level_name": "black_bear_pass",
        "category": "rock",
        "source_license": "CC0-1.0",
        "semantic_level_art_dir": handoff.semantic_level_art_dir,
        "visual_filename": "rock_cliff_01.dae",
        "visual_sha256": hashlib.sha256(dae_good).hexdigest(),
        "object_names": ["base00", "rock_cliff_a500", "Colmesh-1", "nulldetail50"],
        "triangle_count": 1420,
        "max_uv_anisotropy": 1.65,
        "disconnected_colmesh_tetrahedra": 0,
        "materials": [
            {"name": "san_juan_rock_material", "double_sided": False, "textures": ["rock.dds"]}
        ],
        "textures": [
            {
                "filename": "rock.dds",
                "sha256": "a" * 64,
                "exists_on_disk": True,
                "is_png": False,
                "semantic_path": f"{handoff.semantic_level_art_dir}/rock.dds",
            }
        ],
    }
    Path(handoff.manifest_path).write_text(json.dumps(good_manifest), encoding="utf-8")

    ok = svc.validate_handoff(handoff.slot_id)
    assert ok.valid is True
    assert ok.has_colmesh is True and ok.has_nulldetail is True and ok.lod_node_count == 1
    assert ok.issues == []

    # Now stage bad manifest violating tetrahedra, UV stretch, doubleSided roof, and raw PNG on rock
    bad_manifest = dict(good_manifest)
    bad_manifest["max_uv_anisotropy"] = 4.2
    bad_manifest["disconnected_colmesh_tetrahedra"] = 18
    bad_manifest["materials"] = [
        {"name": "metal_roof", "double_sided": True, "textures": ["rock.png"]}
    ]
    bad_manifest["textures"] = [
        {
            "filename": "rock.png",
            "sha256": "",
            "exists_on_disk": True,
            "is_png": True,
            "semantic_path": "/wrong/path/rock.png",
        }
    ]
    Path(handoff.manifest_path).write_text(json.dumps(bad_manifest), encoding="utf-8")
    bad = svc.validate_handoff(handoff.slot_id)
    assert bad.valid is False
    cats = {i.category for i in bad.issues}
    assert {
        "colmesh_tetrahedra",
        "uv_stretch",
        "roof_z_fighting",
        "raw_png_material",
        "path_rebasing",
    } <= cats

    # Tampering with the staged helper raises WorkspaceError immediately
    (Path(handoff.staging_dir) / "beamng_level_static_export.py").write_text(
        "# tampered\n", encoding="utf-8"
    )
    with pytest.raises(WorkspaceError):
        svc.validate_handoff(handoff.slot_id)
