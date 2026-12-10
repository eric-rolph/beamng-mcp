"""Read-only offline BeamNG level, terrain, forest, asset, and DX12 log QA service."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import stat
import struct
import zipfile
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from ..config import Settings
from ..errors import NotFoundError, WorkspaceError
from ..level_qa_models import (
    Dx12ErrorCounters,
    ForestDriftTypeCount,
    LevelAssetLintRequest,
    LevelAssetLintResult,
    LevelDx12LogAuditRequest,
    LevelDx12LogAuditResult,
    LevelForestContactAuditRequest,
    LevelForestContactAuditResult,
    LevelLintIssue,
    LevelTarget,
    LevelTerAuditRequest,
    LevelTerAuditResult,
    RoadAuditSummary,
)
from .mods import ModWorkspace

LEVEL_REALISM_CONTRACT_VERSION = "beamng-level-realism-contract-v1"

AUTOLOAD_PROTECTED_SUBSTRINGS = (
    "/groundmodels/",
    "/dynamicaudioemitters/",
    "/art/sounds/",
    "/art/cubemaps/",
    "/art/skies/",
    "/main/",
)
MEDIA_NO_COMPRESS_EXTS = frozenset(
    {".dds", ".cdae", ".ogg", ".wav", ".mp4", ".jpg", ".jpeg", ".png"}
)
BASE_GAME_PREFIXES = (
    "/core/",
    "/common/",
    "/vehicles/",
    "/art/shapes/",
    "/art/textures/",
    "/levels/common/",
)

PROTECTED_STRUCTURE_KEYWORDS = (
    "house",
    "powerhouse",
    "bridge",
    "cabin",
    "building",
    "barn",
    "shed",
    "depot",
    "church",
    "hotel",
    "courthouse",
    "school",
    "tavern",
    "bar_",
    "shop",
    "store",
    "town106",
)
TREE_BRUSH_KEYWORDS = ("tree", "spruce", "fir", "aspen", "pine", "birch", "cottonwood", "oak")
ROOF_MATERIAL_KEYWORDS = ("roof", "shingle", "standing_seam", "metal_roof")
FOLIAGE_MATERIAL_KEYWORDS = (
    "leaf",
    "leaves",
    "foliage",
    "needle",
    "branch",
    "spruce",
    "fir",
    "aspen",
    "pine",
    "birch",
    "twig",
)
ROCK_MATERIAL_KEYWORDS = ("rock", "cliff", "boulder", "talus", "granite", "shale", "stone")

LUA_PATH_LITERAL_RE = re.compile(r"""['"]((?:/?levels/[^'"\s]+|art/[^'"\s]+))['"]""", re.I)
DAE_NODE_ATTR_RE = re.compile(r"""<node\b[^>]*\b(?:id|name)=["']([^"']+)["']""", re.I)

ON_EXIT_RE = re.compile(r"\bTOTAL\s+onExit\s*\(|\bonExit\s*\(\)", re.I)
D3D12MA_EMPTY_RE = re.compile(r"d3d12ma.*UNFREED\s+ALLOCATION.*D3D12MA_Empty", re.I)
VISIBLE_MESH_COLLISION_RE = re.compile(
    r"Performance:\s*Mesh\s+is\s+using\s+visible\s+collision", re.I
)
PART_DATA_GB_RE = re.compile(r"partData[^0-9]{0,24}([0-9]+(?:\.[0-9]+)?)\s*(GB|MB|B)\b", re.I)
ERROR_LINE_RE = re.compile(r"\|E\||ERROR:", re.I)


def build_level_realism_contract() -> dict[str, Any]:
    """Return versioned BeamNG level-authoring and visual QA laws measured on real maps."""

    return {
        "schema": LEVEL_REALISM_CONTRACT_VERSION,
        "measured_engine_laws": {
            "archive_packaging": {
                "compression": "ZIP_STORED",
                "rationale": (
                    ".dds, .cdae, and .ogg assets are already compressed; ZIP_STORED eliminates "
                    "runtime decompression overhead and improves multi-GB level load stability."
                ),
            },
            "terrain_ter_v9": {
                "grid_sizes": [1024, 2048, 4096, 8192],
                "height_encoding": (
                    "uint16 scaled by maxHeight / 65535.0 above TerrainBlock.position[2]"
                ),
                "post_edit_invariants": [
                    "Clamp cumulative terrain delta against immutable reference .ter",
                    "Preserve >=20 m zero-carve buffer around protected buildings and bridges",
                    (
                        "Relative-offset resnap forest4.json props "
                        "(new_z = orig_z + delta_ter_z) on modified cells"
                    ),
                ],
            },
            "collision_and_lods": {
                "drivable_colmesh": (
                    "Continuous welded Colmesh-1 surface; never disconnected per-triangle "
                    "tetrahedra"
                ),
                "visible_mesh_collision": (
                    "Forbidden (0 warnings allowed); causes severe GPU/physics stalls"
                ),
                "static_lods": (
                    "Multi-tier LODs + nulldetail<N> culling required on all new static "
                    ".cdae assets"
                ),
            },
            "materials_and_shimmer": {
                "foliage_anti_shimmer": {
                    "max_specular": 0.25,
                    "max_detail_freq": 2.2,
                    "max_detail_amp": 0.08,
                    "require_anisotropic": True,
                    "ban_dynamic_cubemap": True,
                    "ban_raw_png_textures": True,
                },
                "roof_z_fighting": {
                    "ban_doublesided_roofs": True,
                    "min_coplanar_separation_mm": 20.0,
                },
                "decal_render_priority": "Lower renderPriority draws ON TOP",
                "waterfall_uv_flow_law": (
                    "scrollDir.y * (dV/dZ) > 0 flows DOWNHILL; "
                    "verify with static-camera optical flow"
                ),
            },
            "dx12_log_qualification": {
                "pre_shutdown_error_budget": 0,
                "error_counters": [
                    "d3d12_device_removed_or_hung",
                    "d3d12_general_errors",
                    "vertex_or_index_arena_errors",
                    "texture_load_errors",
                    "material_compile_errors",
                    "flexmesh_or_dae_errors",
                    "lua_runtime_errors",
                ],
                "post_onexit_d3d12ma_empty": (
                    "D3D12MA_Empty unfreed allocation notices strictly after TOTAL onExit() "
                    "are benign engine teardown notices when all 7 pre-shutdown counters are 0."
                ),
            },
            "autoload_protected_directories": list(AUTOLOAD_PROTECTED_SUBSTRINGS),
        },
        "visual_critic_pillars": [
            (
                "1. Value, Exposure & Color Grading Harmony "
                "(>= 8/10, dual midday 0.995 + low sun 0.795)"
            ),
            "2. Geological Believability & Scale Read — Near & Far (>= 8/10)",
            "3. Botanical & Silhouette Craft — Trees, Shrubs & Forest Floor (>= 8/10)",
            (
                "4. Hydrological & Terrain Integration "
                "(>= 8/10, step-pool drops & downhill optical flow)"
            ),
            ("5. Materiality & Seamless Surface Transitions (>= 8/10, >=0.12-0.15m buried skirts)"),
            "6. Artistic Merit, Composition & Driven-Before Immersion (>= 8/10)",
        ],
    }


def _is_reparse(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    attrs = int(getattr(st, "st_file_attributes", 0))
    return stat.S_ISLNK(st.st_mode) or bool(attrs & reparse_flag)


def _check_contained(root: Path, candidate: Path) -> Path:
    resolved_root = root.expanduser().resolve()
    if not resolved_root.exists():
        raise NotFoundError(f"Configured root does not exist: {resolved_root}")
    # Check intermediate components for symlinks/junctions
    rel_parts = candidate.parts[len(root.parts) :] if candidate.is_absolute() else candidate.parts
    cur = resolved_root
    for part in rel_parts:
        cur = cur / part
        if _is_reparse(cur):
            raise WorkspaceError(f"Symlink or reparse point rejected in audit path: {cur.name}")
    resolved_cand = candidate.resolve()
    if not resolved_cand.is_relative_to(resolved_root):
        raise WorkspaceError("Requested audit target escapes its confined root directory")
    if not resolved_cand.exists():
        raise NotFoundError(f"Audit target not found: {resolved_cand.name}")
    return resolved_cand


class _LevelSource:
    """Read-only abstraction over either a .zip archive or an unpacked level directory."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.is_zip = path.is_file() and path.suffix.lower() == ".zip"
        self._zf: zipfile.ZipFile | None = None
        self._files: list[str] = []
        self._lower_map: dict[str, str] = {}
        self._sizes: dict[str, int] = {}
        self._compress_types: dict[str, int] = {}

    def __enter__(self) -> _LevelSource:
        if self.is_zip:
            try:
                self._zf = zipfile.ZipFile(self.path, "r")
            except zipfile.BadZipFile as exc:
                raise WorkspaceError(f"Invalid ZIP archive {self.path.name}: {exc}") from exc
            for info in self._zf.infolist():
                if info.is_dir():
                    continue
                norm = info.filename.replace("\\", "/").lstrip("/")
                self._files.append(norm)
                self._lower_map[norm.lower()] = info.filename
                self._sizes[norm] = info.file_size
                self._compress_types[norm] = info.compress_type
        elif self.path.is_dir():
            for p in sorted(self.path.rglob("*")):
                if _is_reparse(p) or not p.is_file():
                    continue
                rel = p.relative_to(self.path).as_posix()
                self._files.append(rel)
                self._lower_map[rel.lower()] = rel
                self._sizes[rel] = p.stat().st_size
                self._compress_types[rel] = zipfile.ZIP_STORED
        else:
            raise WorkspaceError(f"Level target must be a directory or .zip file: {self.path.name}")
        return self

    def __exit__(self, *_: object) -> None:
        if self._zf is not None:
            self._zf.close()
            self._zf = None

    @property
    def files(self) -> list[str]:
        return self._files

    def has_lower(self, rel_lower: str) -> bool:
        return rel_lower.lstrip("/") in self._lower_map

    def resolve_member(self, rel: str) -> str | None:
        return self._lower_map.get(rel.replace("\\", "/").lstrip("/").lower())

    def file_size(self, norm: str) -> int:
        return self._sizes.get(norm, 0)

    def compress_type(self, norm: str) -> int:
        return self._compress_types.get(norm, zipfile.ZIP_STORED)

    def read_bytes(self, norm_or_raw: str) -> bytes:
        if self._zf is not None:
            actual = self._lower_map.get(
                norm_or_raw.replace("\\", "/").lstrip("/").lower(), norm_or_raw
            )
            return self._zf.read(actual)
        actual = self._lower_map.get(
            norm_or_raw.replace("\\", "/").lstrip("/").lower(), norm_or_raw
        )
        return (self.path / actual).read_bytes()

    def iter_text_lines(self, norm: str) -> Iterator[str]:
        if self._zf is not None:
            actual = self._lower_map.get(norm.lower(), norm)
            with self._zf.open(actual, "r") as fh:
                for raw in fh:
                    yield raw.decode("utf-8", errors="replace")
        else:
            actual = self._lower_map.get(norm.lower(), norm)
            with (self.path / actual).open("r", encoding="utf-8", errors="replace") as fh:
                yield from fh


@dataclass(frozen=True)
class _TerrainGrid:
    ter_version: int
    size: int
    square_size_m: float
    max_height_m: float
    origin_xyz: tuple[float, float, float]
    heights_u16: NDArray[np.uint16]
    material_names: list[str]

    def sample_elevation_m(self, pts_xy: NDArray[np.float64]) -> NDArray[np.float64]:
        ox, oy, oz = self.origin_xyz
        cols = np.clip((pts_xy[:, 0] - ox) / self.square_size_m, 0.0, self.size - 1.0001)
        rows = np.clip((pts_xy[:, 1] - oy) / self.square_size_m, 0.0, self.size - 1.0001)
        c0 = np.floor(cols).astype(np.int64)
        r0 = np.floor(rows).astype(np.int64)
        c1 = np.minimum(c0 + 1, self.size - 1)
        r1 = np.minimum(r0 + 1, self.size - 1)
        fc = cols - c0
        fr = rows - r0
        h = self.heights_u16
        z00 = h[r0, c0].astype(np.float64)
        z10 = h[r0, c1].astype(np.float64)
        z01 = h[r1, c0].astype(np.float64)
        z11 = h[r1, c1].astype(np.float64)
        interp = (
            (1.0 - fc) * (1.0 - fr) * z00
            + fc * (1.0 - fr) * z10
            + (1.0 - fc) * fr * z01
            + fc * fr * z11
        )
        return oz + interp * (self.max_height_m / 65535.0)

    def in_bounds_mask(
        self, pts_xy: NDArray[np.float64], margin_px: float = 4.0
    ) -> NDArray[np.bool_]:
        ox, oy, _ = self.origin_xyz
        cols = (pts_xy[:, 0] - ox) / self.square_size_m
        rows = (pts_xy[:, 1] - oy) / self.square_size_m
        hi = float(self.size - 1) - margin_px
        return (cols >= margin_px) & (cols <= hi) & (rows >= margin_px) & (rows <= hi)


def _parse_ter_bytes(
    data: bytes,
    *,
    square_size_m: float,
    max_height_m: float,
    origin_xyz: tuple[float, float, float],
) -> _TerrainGrid:
    if len(data) < 5:
        raise WorkspaceError("Terrain .ter file is truncated (< 5 bytes)")
    version, size = struct.unpack_from("<BI", data, 0)
    if size <= 0 or size > 16384 or (size & (size - 1)) != 0:
        raise WorkspaceError(f"Unsupported .ter grid dimension: {size}")
    h_bytes = size * size * 2
    if len(data) < 5 + h_bytes:
        raise WorkspaceError(f"Terrain .ter heightfield truncated for {size}x{size} grid")
    heights_u16 = np.frombuffer(data, dtype="<u2", count=size * size, offset=5).reshape(
        (size, size)
    )

    materials: list[str] = []
    pos = 5 + h_bytes + (size * size)
    if pos + 4 <= len(data):
        (mat_count,) = struct.unpack_from("<I", data, pos)
        pos += 4
        if 0 <= mat_count <= 256:
            for _ in range(mat_count):
                if pos >= len(data):
                    break
                slen = data[pos]
                pos += 1
                if pos + slen > len(data):
                    break
                materials.append(data[pos : pos + slen].decode("utf-8", errors="replace"))
                pos += slen
    return _TerrainGrid(
        ter_version=int(version),
        size=int(size),
        square_size_m=float(square_size_m),
        max_height_m=float(max_height_m),
        origin_xyz=origin_xyz,
        heights_u16=heights_u16,
        material_names=materials,
    )


def _find_terrain_and_scene_objects(
    src: _LevelSource,
) -> tuple[str, dict[str, Any] | None, list[dict[str, Any]], list[tuple[float, float, float]]]:
    """Scan main/*.json for TerrainBlock, DecalRoads, and protected TSStatic structure centroids."""
    level_name = "unknown"
    terrain_block: dict[str, Any] | None = None
    roads: list[dict[str, Any]] = []
    structures: list[tuple[float, float, float]] = []

    main_jsons = [f for f in src.files if "/main/" in f.lower() and f.lower().endswith(".json")]
    for mj in main_jsons:
        parts = mj.split("/")
        if len(parts) >= 2 and parts[0].lower() == "levels" and level_name == "unknown":
            level_name = parts[1]
        for line in src.iter_text_lines(mj):
            s = line.strip()
            if not s or not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            cls = obj.get("class")
            if cls == "TerrainBlock" and terrain_block is None:
                terrain_block = obj
            elif cls == "DecalRoad":
                roads.append(obj)
            elif cls == "TSStatic":
                name_low = str(obj.get("name", "")).lower()
                shape_low = str(obj.get("shapeName", "")).lower()
                if any(k in name_low or k in shape_low for k in PROTECTED_STRUCTURE_KEYWORDS):
                    pos = obj.get("position")
                    if isinstance(pos, list) and len(pos) >= 3:
                        with contextlib.suppress(TypeError, ValueError):
                            structures.append((float(pos[0]), float(pos[1]), float(pos[2])))
    return level_name, terrain_block, roads, structures


def _resample_road_nodes(
    nodes: list[Any], step_m: float = 2.0
) -> tuple[NDArray[np.float64], NDArray[np.float64], float]:
    pts = np.asarray([[float(nd[0]), float(nd[1])] for nd in nodes], dtype=np.float64)
    zs = np.asarray([float(nd[2]) for nd in nodes], dtype=np.float64)
    widths = [float(nd[3]) for nd in nodes if len(nd) >= 4]
    width_m = float(np.median(widths)) if widths else 4.0
    ds = np.hypot(np.diff(pts[:, 0]), np.diff(pts[:, 1]))
    cum = np.concatenate([[0.0], np.cumsum(ds)])
    total = float(cum[-1])
    if total < step_m:
        return pts, zs, max(2.0, width_m)
    n_samples = max(4, min(4000, math.ceil(total / step_m) + 1))
    s_new = np.linspace(0.0, total, n_samples)
    xs = np.interp(s_new, cum, pts[:, 0])
    ys = np.interp(s_new, cum, pts[:, 1])
    zn = np.interp(s_new, cum, zs)
    return np.column_stack([xs, ys]), zn, max(2.0, width_m)


def _moving_average_1d(vals: NDArray[np.float64], radius: int = 4) -> NDArray[np.float64]:
    if len(vals) < 3:
        return vals.copy()
    k = min(radius, max(1, (len(vals) - 1) // 2))
    padded = np.pad(vals, (k, k), mode="edge")
    kernel = np.ones(2 * k + 1, dtype=np.float64) / float(2 * k + 1)
    return np.convolve(padded, kernel, mode="valid")


def _audit_single_road(
    ter: _TerrainGrid,
    road: dict[str, Any],
    *,
    max_spike_m: float,
    max_p95_cross_deg: float,
    max_hover_p95_m: float,
) -> RoadAuditSummary | None:
    nodes = road.get("nodes")
    if not isinstance(nodes, list) or len(nodes) < 4:
        return None
    pts_xy, z_nodes, width_m = _resample_road_nodes(nodes, step_m=2.0)
    if float(np.mean(ter.in_bounds_mask(pts_xy, margin_px=4.0))) < 0.90:
        return None

    z_ter = ter.sample_elevation_m(pts_xy)
    if float(np.mean(z_ter > (ter.origin_xyz[2] + 0.5))) < 0.90:
        return None

    seg_ds = np.maximum(0.25, np.hypot(np.diff(pts_xy[:, 0]), np.diff(pts_xy[:, 1])))
    length_m = float(np.sum(seg_ds))

    # Longitudinal spike relative to local smooth macro trend (~16m window)
    trend = _moving_average_1d(_moving_average_1d(z_ter, radius=4), radius=4)
    spike_m = float(np.max(np.abs(z_ter - trend)))

    # Grade
    dz_step = np.abs(np.diff(z_ter))
    max_grade_deg = float(np.degrees(np.arctan(np.max(dz_step / seg_ds))))

    # Cross-slope and flank slope using tangent normals
    tang = np.zeros_like(pts_xy)
    tang[1:-1] = pts_xy[2:] - pts_xy[:-2]
    tang[0] = pts_xy[1] - pts_xy[0]
    tang[-1] = pts_xy[-1] - pts_xy[-2]
    tnorm = np.maximum(1e-6, np.hypot(tang[:, 0], tang[:, 1]))
    nx = -tang[:, 1] / tnorm
    ny = tang[:, 0] / tnorm

    half_w = max(1.5, width_m * 0.5)
    left_xy = np.column_stack([pts_xy[:, 0] + nx * half_w, pts_xy[:, 1] + ny * half_w])
    right_xy = np.column_stack([pts_xy[:, 0] - nx * half_w, pts_xy[:, 1] - ny * half_w])
    z_l = ter.sample_elevation_m(left_xy)
    z_r = ter.sample_elevation_m(right_xy)
    cross_deg = np.degrees(np.arctan(np.abs(z_l - z_r) / (2.0 * half_w)))
    p95_cross = float(np.percentile(cross_deg, 95))

    flank_off = half_w + 4.0
    fl_l = np.column_stack([pts_xy[:, 0] + nx * flank_off, pts_xy[:, 1] + ny * flank_off])
    fl_r = np.column_stack([pts_xy[:, 0] - nx * flank_off, pts_xy[:, 1] - ny * flank_off])
    flank_deg = np.degrees(
        np.arctan(
            np.maximum(
                np.abs(ter.sample_elevation_m(fl_l) - z_l),
                np.abs(ter.sample_elevation_m(fl_r) - z_r),
            )
            / 4.0
        )
    )
    flank_p95 = float(np.percentile(flank_deg, 95))

    hover_p95 = float(np.percentile(np.abs(z_nodes - z_ter), 95))

    failing: list[str] = []
    if spike_m > max_spike_m:
        failing.append(f"spike>{max_spike_m:.2f}m")
    if p95_cross > max_p95_cross_deg:
        failing.append(f"cross>{max_p95_cross_deg:.1f}deg")
    if hover_p95 > max_hover_p95_m:
        failing.append(f"hover>{max_hover_p95_m:.2f}m")

    return RoadAuditSummary(
        name=str(road.get("name") or "<unnamed>"),
        material=str(road.get("material") or ""),
        passed=len(failing) == 0,
        length_m=round(length_m, 1),
        width_m=round(width_m, 2),
        max_spike_m=round(spike_m, 3),
        p95_cross_deg=round(p95_cross, 2),
        hover_p95_m=round(hover_p95, 3),
        max_grade_deg=round(max_grade_deg, 2),
        flank_slope_p95_deg=round(flank_p95, 2),
        start_xyz=(
            round(float(pts_xy[0, 0]), 2),
            round(float(pts_xy[0, 1]), 2),
            round(float(z_ter[0]), 2),
        ),
        failing_checks=failing,
    )


def _extract_material_refs(obj: Any, found: set[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and (
                "map" in k.lower()
                or "texture" in k.lower()
                or k.lower() in {"shapename", "filename"}
            ):
                if "/" in v or "." in v:
                    found.add(v.replace("\\", "/"))
            else:
                _extract_material_refs(v, found)
    elif isinstance(obj, list):
        for item in obj:
            _extract_material_refs(item, found)


class LevelQAService:
    """Path-confined, strictly read-only offline QA service for BeamNG levels & logs."""

    def __init__(self, settings: Settings, mods: ModWorkspace) -> None:
        self._settings = settings
        self._mods = mods

    def _resolve_target(self, target: LevelTarget) -> tuple[Path, str]:
        if target.source == "workspace_mod":
            root = (self._mods.root / "mods").resolve()
            path = _check_contained(root, root / target.name)
            return path, f"workspace_mod:{target.name}"

        if target.source == "workspace_artifact":
            root = self._mods.artifacts.resolve()
            fname = target.name if target.name.lower().endswith(".zip") else f"{target.name}.zip"
            path = _check_contained(root, root / fname)
            return path, f"workspace_artifact:{fname}"

        if target.source == "installed_mod_zip":
            user_dir = self._settings.beamng.user
            if user_dir is None:
                raise NotFoundError("BeamNG user folder is not configured or detected")
            mods_dir = (user_dir / "mods").resolve()
            path = _check_contained(mods_dir, mods_dir / target.name)
            return path, f"installed_mod_zip:{target.name}"

        # source == "audit_root"
        roots = self._settings.workspace.allowed_audit_roots
        if target.root_index >= len(roots):
            raise WorkspaceError(
                "audit_root requested, but workspace.allowed_audit_roots does not have "
                f"index {target.root_index}. Configure workspace.allowed_audit_roots explicitly."
            )
        base = roots[target.root_index].expanduser().resolve()
        path = _check_contained(base, base / target.name)
        return path, f"audit_root[{target.root_index}]:{target.name}"

    def _resolve_log_path(self, request: LevelDx12LogAuditRequest) -> Path:
        if request.source == "user_folder":
            user_dir = self._settings.beamng.user
            if user_dir is None:
                raise NotFoundError("BeamNG user folder is not configured or detected")
            return _check_contained(user_dir.resolve(), user_dir.resolve() / request.log_name)
        roots = self._settings.workspace.allowed_audit_roots
        if request.root_index >= len(roots):
            raise WorkspaceError(
                "audit_root log requested, but workspace.allowed_audit_roots does not have "
                f"index {request.root_index}."
            )
        base = roots[request.root_index].expanduser().resolve()
        return _check_contained(base, base / request.log_name)

    def audit_terrain_and_roads(self, request: LevelTerAuditRequest) -> LevelTerAuditResult:
        target_path, label = self._resolve_target(request.target)
        with _LevelSource(target_path) as src:
            level_name, tb, roads, structures = _find_terrain_and_scene_objects(src)
            if tb is None or "terrainFile" not in tb:
                raise NotFoundError(f"No TerrainBlock found inside {label}")

            ter_rel = str(tb["terrainFile"]).lstrip("/").replace("\\", "/")
            actual_ter = src.resolve_member(ter_rel)
            if actual_ter is None:
                raise NotFoundError(f"TerrainBlock references missing terrainFile: {ter_rel}")

            pos_raw = tb.get("position", [0.0, 0.0, 0.0])
            origin = (float(pos_raw[0]), float(pos_raw[1]), float(pos_raw[2]))
            ter = _parse_ter_bytes(
                src.read_bytes(actual_ter),
                square_size_m=float(tb.get("squareSize", 2.0)),
                max_height_m=float(tb.get("maxHeight", 1000.0)),
                origin_xyz=origin,
            )

            scale = ter.max_height_m / 65535.0
            active = ter.heights_u16 > 5
            active_pct = float(np.mean(active) * 100.0)
            if np.any(active):
                elev_min = origin[2] + float(np.min(ter.heights_u16[active])) * scale
                elev_max = origin[2] + float(np.max(ter.heights_u16[active])) * scale
            else:
                elev_min = origin[2]
                elev_max = origin[2]

            wanted_names = {n.lower() for n in request.road_names}
            drivable_roads: list[dict[str, Any]] = []
            for rd in roads:
                drv = float(
                    rd.get("drivability", 1.0) if rd.get("drivability") is not None else 1.0
                )
                if drv <= 0.0:
                    continue
                if not request.include_hidden_roads and bool(rd.get("hidden", False)):
                    continue
                if wanted_names and str(rd.get("name", "")).lower() not in wanted_names:
                    continue
                drivable_roads.append(rd)

            summaries: list[RoadAuditSummary] = []
            for rd in drivable_roads:
                if len(summaries) >= request.max_roads:
                    break
                rep = _audit_single_road(
                    ter,
                    rd,
                    max_spike_m=request.max_spike_m,
                    max_p95_cross_deg=request.max_p95_cross_deg,
                    max_hover_p95_m=request.max_hover_p95_m,
                )
                if rep is not None:
                    summaries.append(rep)

            passing = sum(1 for s in summaries if s.passed)
            failing = len(summaries) - passing
            mean_spike = (
                round(sum(s.max_spike_m for s in summaries) / len(summaries), 4)
                if summaries
                else 0.0
            )
            mean_cross = (
                round(sum(s.p95_cross_deg for s in summaries) / len(summaries), 2)
                if summaries
                else 0.0
            )
            mean_hover = (
                round(sum(s.hover_p95_m for s in summaries) / len(summaries), 4)
                if summaries
                else 0.0
            )

            worst = sorted(
                summaries,
                key=lambda s: (s.passed, -(s.max_spike_m + s.hover_p95_m + s.p95_cross_deg / 20.0)),
            )[:25]

            return LevelTerAuditResult(
                passed=(failing == 0),
                target_label=label,
                level_name=level_name,
                terrain_file=ter_rel,
                ter_version=ter.ter_version,
                size_x=ter.size,
                size_y=ter.size,
                square_size_m=ter.square_size_m,
                max_height_m=ter.max_height_m,
                origin_xyz=origin,
                material_count=len(ter.material_names),
                material_names=ter.material_names[:64],
                elevation_min_m=round(elev_min, 2),
                elevation_max_m=round(elev_max, 2),
                active_cell_pct=round(active_pct, 2),
                drivable_roads_total=len(drivable_roads),
                audited_roads_count=len(summaries),
                passing_roads_count=passing,
                failing_roads_count=failing,
                mean_max_spike_m=mean_spike,
                mean_p95_cross_deg=mean_cross,
                mean_hover_p95_m=mean_hover,
                protected_structures_count=len(structures),
                worst_roads=worst,
            )

    def audit_forest_contact(
        self, request: LevelForestContactAuditRequest
    ) -> LevelForestContactAuditResult:
        target_path, label = self._resolve_target(request.target)
        ref_path: Path | None = None
        if request.reference is not None:
            ref_path, _ = self._resolve_target(request.reference)

        with _LevelSource(target_path) as cand_src:
            _, tb, _, structures = _find_terrain_and_scene_objects(cand_src)
            forest_files = sorted(f for f in cand_src.files if f.lower().endswith(".forest4.json"))
            if tb is None or not forest_files:
                return LevelForestContactAuditResult(
                    passed=True,
                    target_label=label,
                    forest_files_checked=len(forest_files),
                    total_items=0,
                    checked_on_modified_cells=0,
                    drifted_over_tol=0,
                    drifted_over_30cm=0,
                    max_residual_drift_m=0.0,
                    severe_floaters_count=0,
                    structure_tree_overlap_count=0,
                )

            ter_rel = str(tb["terrainFile"]).lstrip("/").replace("\\", "/")
            pos_raw = tb.get("position", [0.0, 0.0, 0.0])
            origin = (float(pos_raw[0]), float(pos_raw[1]), float(pos_raw[2]))
            sq = float(tb.get("squareSize", 2.0))
            max_h = float(tb.get("maxHeight", 1000.0))

            cand_ter = _parse_ter_bytes(
                cand_src.read_bytes(ter_rel),
                square_size_m=sq,
                max_height_m=max_h,
                origin_xyz=origin,
            )

            struct_xy = (
                np.asarray([[s[0], s[1]] for s in structures], dtype=np.float64)
                if structures
                else np.empty((0, 2), dtype=np.float64)
            )
            overlap_r2 = (3.5 + request.structure_overlap_margin_m) ** 2

            total_items = 0
            checked_mod = 0
            drifted_tol = 0
            drifted_30 = 0
            max_resid = 0.0
            severe_floaters = 0
            tree_overlaps = 0
            integrity_flags: list[str] = []
            drift_counter: Counter[str] = Counter()

            def _extract_forest(
                src: _LevelSource, fm: str
            ) -> list[tuple[str, float, float, float]]:
                out: list[tuple[str, float, float, float]] = []
                for line in src.iter_text_lines(fm):
                    if '"pos"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    pos = obj.get("pos")
                    if isinstance(pos, list) and len(pos) >= 3:
                        out.append(
                            (
                                str(obj.get("type") or "unknown"),
                                float(pos[0]),
                                float(pos[1]),
                                float(pos[2]),
                            )
                        )
                return out

            ref_ctx = (
                _LevelSource(ref_path) if ref_path is not None else contextlib.nullcontext(None)
            )
            with ref_ctx as ref_src:
                ref_ter: _TerrainGrid | None = None
                changed_mask: NDArray[np.bool_] | None = None
                if ref_src is not None:
                    ref_ter = _parse_ter_bytes(
                        ref_src.read_bytes(ter_rel),
                        square_size_m=sq,
                        max_height_m=max_h,
                        origin_xyz=origin,
                    )
                    scale = max_h / 65535.0
                    dz_grid = (
                        cand_ter.heights_u16.astype(np.int32) - ref_ter.heights_u16.astype(np.int32)
                    ) * scale
                    changed_mask = np.abs(dz_grid) > 1e-4

                for fm in forest_files:
                    cand_items = _extract_forest(cand_src, fm)
                    total_items += len(cand_items)

                    # Reference terrain-delta relative Z-contact check
                    if ref_src is not None and ref_ter is not None and changed_mask is not None:
                        ref_items = _extract_forest(ref_src, fm)
                        if len(ref_items) != len(cand_items):
                            integrity_flags.append(
                                f"forest_item_count_mismatch({fm}:ref={len(ref_items)},cand={len(cand_items)})"
                            )
                        elif np.any(changed_mask):
                            mod_idxs: list[int] = []
                            mod_xy: list[list[float]] = []
                            for idx, (_, wx, wy, _) in enumerate(ref_items):
                                c = round((wx - origin[0]) / sq)
                                r = round((wy - origin[1]) / sq)
                                if 1 <= c < ref_ter.size - 1 and 1 <= r < ref_ter.size - 1:
                                    if np.any(changed_mask[r - 1 : r + 2, c - 1 : c + 2]):
                                        mod_idxs.append(idx)
                                        mod_xy.append([wx, wy])
                            if mod_idxs:
                                xy_arr = np.asarray(mod_xy, dtype=np.float64)
                                exp_dz = cand_ter.sample_elevation_m(
                                    xy_arr
                                ) - ref_ter.sample_elevation_m(xy_arr)
                                xy_tampered = 0
                                for j, idx in enumerate(mod_idxs):
                                    checked_mod += 1
                                    btype, ox_i, oy_i, oz_i = ref_items[idx]
                                    _, cx_i, cy_i, cz_i = cand_items[idx]
                                    if abs(cx_i - ox_i) > 0.05 or abs(cy_i - oy_i) > 0.05:
                                        xy_tampered += 1
                                    resid = abs((cz_i - oz_i) - float(exp_dz[j]))
                                    max_resid = max(max_resid, resid)
                                    if resid > request.tolerance_m:
                                        drifted_tol += 1
                                        drift_counter[btype] += 1
                                    if resid > 0.30:
                                        drifted_30 += 1
                                if xy_tampered > 0:
                                    integrity_flags.append(
                                        f"forest_item_xy_tampered({fm}:count={xy_tampered})"
                                    )

                    # Absolute float & structure-tree overlap audit on candidate items
                    if cand_items:
                        pts_xy = np.asarray([[it[1], it[2]] for it in cand_items], dtype=np.float64)
                        pts_z = np.asarray([it[3] for it in cand_items], dtype=np.float64)
                        in_b = cand_ter.in_bounds_mask(pts_xy, margin_px=2.0)
                        if np.any(in_b):
                            tz = cand_ter.sample_elevation_m(pts_xy[in_b])
                            active_h = tz > (origin[2] + 0.5)
                            dz_abs = pts_z[in_b] - tz
                            severe_floaters += int(
                                np.sum(active_h & (dz_abs > request.severe_float_m))
                            )

                        if request.check_structure_tree_overlaps and len(struct_xy) > 0:
                            tree_pts = np.asarray(
                                [
                                    [it[1], it[2]]
                                    for it in cand_items
                                    if any(k in it[0].lower() for k in TREE_BRUSH_KEYWORDS)
                                ],
                                dtype=np.float64,
                            )
                            if len(tree_pts) > 0:
                                sx0, sx1 = (
                                    float(np.min(struct_xy[:, 0])) - 10.0,
                                    float(np.max(struct_xy[:, 0])) + 10.0,
                                )
                                sy0, sy1 = (
                                    float(np.min(struct_xy[:, 1])) - 10.0,
                                    float(np.max(struct_xy[:, 1])) + 10.0,
                                )
                                near = tree_pts[
                                    (tree_pts[:, 0] >= sx0)
                                    & (tree_pts[:, 0] <= sx1)
                                    & (tree_pts[:, 1] >= sy0)
                                    & (tree_pts[:, 1] <= sy1)
                                ]
                                for tx, ty in near:
                                    d2 = (struct_xy[:, 0] - tx) ** 2 + (struct_xy[:, 1] - ty) ** 2
                                    if float(np.min(d2)) <= overlap_r2:
                                        tree_overlaps += 1

            passed = (
                drifted_tol == 0
                and len(integrity_flags) == 0
                and (tree_overlaps == 0 if request.check_structure_tree_overlaps else True)
            )
            return LevelForestContactAuditResult(
                passed=passed,
                target_label=label,
                forest_files_checked=len(forest_files),
                total_items=total_items,
                checked_on_modified_cells=checked_mod,
                drifted_over_tol=drifted_tol,
                drifted_over_30cm=drifted_30,
                max_residual_drift_m=round(max_resid, 4),
                severe_floaters_count=severe_floaters,
                structure_tree_overlap_count=tree_overlaps,
                integrity_flags=integrity_flags,
                top_drifted_types=[
                    ForestDriftTypeCount(brush_type=bt, count=cnt)
                    for bt, cnt in drift_counter.most_common(20)
                ],
            )

    def audit_level_assets(self, request: LevelAssetLintRequest) -> LevelAssetLintResult:
        target_path, label = self._resolve_target(request.target)
        issues: list[LevelLintIssue] = []

        def _add_issue(severity: str, category: str, path: str | None, message: str) -> None:
            if len(issues) < request.max_issues:
                issues.append(
                    LevelLintIssue(
                        severity="error" if severity == "error" else "warning",
                        category=category,
                        path=path,
                        message=message,
                    )
                )

        with _LevelSource(target_path) as src:
            files = src.files
            compressed_media = 0
            if src.is_zip:
                for f in files:
                    ext = Path(f).suffix.lower()
                    if ext in MEDIA_NO_COMPRESS_EXTS and src.compress_type(f) != zipfile.ZIP_STORED:
                        compressed_media += 1
                if compressed_media > 0:
                    _add_issue(
                        "warning",
                        "zip_compression",
                        None,
                        (
                            f"{compressed_media} pre-compressed media files use ZIP_DEFLATED "
                            "instead of ZIP_STORED"
                        ),
                    )

            referenced_paths: set[str] = set()
            lua_protected_prefixes: list[str] = []
            scene_actor_names: set[str] = set()

            # 1. Scan Lua files for dynamic runtime asset directories
            for f in files:
                if not f.lower().endswith(".lua"):
                    continue
                try:
                    txt = src.read_bytes(f).decode("utf-8", errors="replace")
                except OSError:
                    continue
                for m in LUA_PATH_LITERAL_RE.finditer(txt):
                    lit = m.group(1).lstrip("/").lower()
                    if lit.endswith("/"):
                        lua_protected_prefixes.append(lit)
                    else:
                        referenced_paths.add(lit)

            # 2. Scan main/*.json scene files for actor names & asset refs
            for f in files:
                fl = f.lower()
                if "/main/" not in fl or not fl.endswith(".json"):
                    continue
                for line in src.iter_text_lines(f):
                    s = line.strip()
                    if not s or not s.startswith("{"):
                        continue
                    try:
                        obj = json.loads(s)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    aname = str(obj.get("name") or "").strip()
                    if aname:
                        scene_actor_names.add(aname)
                    for key in ("shapeName", "terrainFile", "filename", "material"):
                        val = obj.get(key)
                        if isinstance(val, str) and (
                            "/" in val
                            or val.lower().endswith((".dae", ".cdae", ".ter", ".ogg", ".wav"))
                        ):
                            referenced_paths.add(val.replace("\\", "/").lstrip("/").lower())

            # 3. Scan *.materials.json for refs, raw .png, roof doubleSided, shimmer & collisions
            raw_png_mat = 0
            roof_double = 0
            foliage_shimmer = 0
            sim_collisions = 0
            mat_refs: set[str] = set()

            for f in files:
                fl = f.lower()
                if not fl.endswith("materials.json"):
                    continue
                try:
                    mat_doc = json.loads(src.read_bytes(f).decode("utf-8", errors="replace"))
                except (json.JSONDecodeError, OSError):
                    _add_issue("error", "invalid_json", f, "Malformed materials.json")
                    continue
                if not isinstance(mat_doc, dict):
                    continue
                for mat_key, mat_val in mat_doc.items():
                    if not isinstance(mat_val, dict):
                        continue
                    mname = str(mat_val.get("name") or mat_key)
                    ml = mname.lower()
                    if mname in scene_actor_names and not ml.endswith("_material"):
                        sim_collisions += 1
                        _add_issue(
                            "warning",
                            "sim_name_collision",
                            f,
                            (
                                f"Material '{mname}' collides with scene actor name "
                                "(suffix with _material)"
                            ),
                        )

                    local_refs: set[str] = set()
                    _extract_material_refs(mat_val, local_refs)
                    for r in local_refs:
                        rl = r.lstrip("/").lower()
                        mat_refs.add(rl)
                        referenced_paths.add(rl)

                    is_roof = any(k in ml for k in ROOF_MATERIAL_KEYWORDS)
                    is_foliage = any(k in ml for k in FOLIAGE_MATERIAL_KEYWORDS)
                    is_rock = any(k in ml for k in ROCK_MATERIAL_KEYWORDS)

                    if is_roof and bool(mat_val.get("doubleSided", False)):
                        roof_double += 1
                        _add_issue(
                            "error",
                            "roof_z_fighting",
                            f,
                            (
                                f"Roof material '{mname}' sets doubleSided=true "
                                "(triggers distant roof-edge z-fighting)"
                            ),
                        )

                    if (is_foliage or is_rock) and any(
                        r.lower().endswith(".png") for r in local_refs
                    ):
                        raw_png_mat += 1
                        _add_issue(
                            "warning",
                            "raw_png_material",
                            f,
                            (
                                f"Active foliage/rock material '{mname}' references uncompressed "
                                ".png instead of mipmapped .dds"
                            ),
                        )

                    if is_foliage:
                        if bool(mat_val.get("dynamicCubemap", False)):
                            foliage_shimmer += 1
                            _add_issue(
                                "warning",
                                "foliage_shimmer",
                                f,
                                (
                                    f"Foliage material '{mname}' enables dynamicCubemap=true "
                                    "(causes distant shimmer)"
                                ),
                            )
                        stages = mat_val.get("Stages") or mat_val.get("stages") or []
                        if isinstance(stages, list):
                            for stg in stages:
                                if not isinstance(stg, dict):
                                    continue
                                spec = stg.get("specular")
                                if isinstance(spec, list) and any(
                                    isinstance(v, (int, float)) and float(v) > 0.25
                                    for v in spec[:3]
                                ):
                                    foliage_shimmer += 1
                                    _add_issue(
                                        "warning",
                                        "foliage_shimmer",
                                        f,
                                        (
                                            f"Foliage material '{mname}' specular > 0.25 "
                                            "(causes temporal sparkle)"
                                        ),
                                    )
                                    break

            # 4. Scan managedItemData.json for windScale / detailFreq / detailAmp shimmer traps
            for f in files:
                if not f.lower().endswith("manageditemdata.json"):
                    continue
                try:
                    doc = json.loads(src.read_bytes(f).decode("utf-8", errors="replace"))
                except (json.JSONDecodeError, OSError):
                    continue
                if not isinstance(doc, dict):
                    continue
                for iname, ival in doc.items():
                    if not isinstance(ival, dict):
                        continue
                    sf = ival.get("shapeFile")
                    if isinstance(sf, str):
                        referenced_paths.add(sf.replace("\\", "/").lstrip("/").lower())
                    if any(k in iname.lower() for k in TREE_BRUSH_KEYWORDS):
                        dfreq = ival.get("detailFreq")
                        damp = ival.get("detailAmp")
                        if (isinstance(dfreq, (int, float)) and float(dfreq) > 2.2) or (
                            isinstance(damp, (int, float)) and float(damp) > 0.08
                        ):
                            foliage_shimmer += 1
                            _add_issue(
                                "warning",
                                "foliage_shimmer",
                                f,
                                (
                                    f"Forest item '{iname}' exceeds calm wind bounds "
                                    f"(detailFreq={dfreq}, detailAmp={damp})"
                                ),
                            )

            # 5. Missing level-local reference check
            missing_refs = 0
            for ref in sorted(referenced_paths):
                if any(ref.startswith(pref.lstrip("/")) for pref in BASE_GAME_PREFIXES):
                    continue
                if not ref.startswith("levels/"):
                    continue
                if src.has_lower(ref):
                    continue
                # BeamNG resolves .dae <-> .cdae and base texture <-> .dds transparently
                stem = ref.rsplit(".", 1)[0] if "." in ref else ref
                if any(
                    src.has_lower(alt)
                    for alt in (f"{stem}.cdae", f"{stem}.dae", f"{stem}.dds", f"{stem}.png")
                ):
                    continue
                missing_refs += 1
                _add_issue(
                    "error",
                    "missing_ref",
                    ref,
                    f"Referenced level asset not found in archive: {ref}",
                )

            # 6. Bounded .dae LOD / Colmesh-1 check
            missing_lod_col = 0
            dae_files = [f for f in files if f.lower().endswith(".dae")][:250]
            for df in dae_files:
                if src.file_size(df) > 10_000_000:
                    continue
                try:
                    raw_txt = src.read_bytes(df).decode("utf-8", errors="replace")
                except OSError:
                    continue
                node_names = {m.group(1).lower() for m in DAE_NODE_ATTR_RE.finditer(raw_txt)}
                has_col = any(n.startswith("colmesh") for n in node_names)
                has_null = any("nulldetail" in n for n in node_names)
                if node_names and not (has_col or has_null):
                    missing_lod_col += 1
                    _add_issue(
                        "warning",
                        "lod_or_colmesh",
                        df,
                        (
                            "Static .dae has no Colmesh-* or nulldetail node "
                            "(Visible Mesh collision / LOD risk)"
                        ),
                    )

            # 7. Optional lossless dead-asset estimate (preserving autoload & Lua dynamic folders)
            unref_count: int | None = None
            unref_mb: float | None = None
            if request.include_prune_estimate:
                unref_c = 0
                unref_b = 0
                for f in files:
                    fl = f.lower()
                    if not fl.startswith("levels/") or "/art/" not in fl:
                        continue
                    if any(sub in f"/{fl}" for sub in AUTOLOAD_PROTECTED_SUBSTRINGS):
                        continue
                    if any(pref in fl for pref in lua_protected_prefixes):
                        continue
                    if fl.endswith(
                        ("materials.json", ".asset.json", ".ter", ".forest4.json", "info.json")
                    ):
                        continue
                    stem = fl.rsplit(".", 1)[0] if "." in fl else fl
                    if fl in referenced_paths or any(
                        alt in referenced_paths
                        for alt in (f"{stem}.dae", f"{stem}.cdae", f"{stem}.dds", f"{stem}.png")
                    ):
                        continue
                    unref_c += 1
                    unref_b += src.file_size(f)
                unref_count = unref_c
                unref_mb = round(unref_b / (1024 * 1024), 2)

            err_count = sum(1 for i in issues if i.severity == "error")
            warn_count = sum(1 for i in issues if i.severity == "warning")
            passed = missing_refs == 0 and roof_double == 0 and err_count == 0

            return LevelAssetLintResult(
                passed=passed,
                target_label=label,
                is_zip=src.is_zip,
                files_scanned=len(files),
                error_count=err_count,
                warning_count=warn_count,
                zip_compression_ok=(compressed_media == 0),
                compressed_media_count=compressed_media,
                missing_refs_count=missing_refs,
                raw_png_material_count=raw_png_mat,
                roof_doublesided_count=roof_double,
                foliage_shimmer_count=foliage_shimmer,
                sim_name_collision_count=sim_collisions,
                missing_lod_or_colmesh_dae_count=missing_lod_col,
                unreferenced_files_count=unref_count,
                unreferenced_mb=unref_mb,
                issues=issues,
            )

    def audit_dx12_log(self, request: LevelDx12LogAuditRequest) -> LevelDx12LogAuditResult:
        log_path = self._resolve_log_path(request)
        on_exit_line: int | None = None
        pre_counts: dict[str, int] = {
            "d3d12_device_removed_or_hung": 0,
            "d3d12_general_errors": 0,
            "vertex_or_index_arena_errors": 0,
            "texture_load_errors": 0,
            "material_compile_errors": 0,
            "flexmesh_or_dae_errors": 0,
            "lua_runtime_errors": 0,
        }
        visible_mesh_warnings = 0
        post_d3d12ma_empty = 0
        post_other_errors = 0
        part_data_peak_gb: float | None = None
        samples: list[str] = []

        lines_scanned = 0
        with log_path.open("r", encoding="utf-8", errors="replace") as fh:
            for lineno, raw_line in enumerate(fh, start=1):
                lines_scanned = lineno
                line = raw_line.strip()
                if not line:
                    continue

                if on_exit_line is None and ON_EXIT_RE.search(line):
                    on_exit_line = lineno

                m_pd = PART_DATA_GB_RE.search(line)
                if m_pd:
                    val = float(m_pd.group(1))
                    unit = m_pd.group(2).upper()
                    gb = (
                        val
                        if unit == "GB"
                        else (val / 1024.0 if unit == "MB" else val / (1024.0**3))
                    )
                    part_data_peak_gb = max(part_data_peak_gb or 0.0, round(gb, 3))

                if VISIBLE_MESH_COLLISION_RE.search(line):
                    visible_mesh_warnings += 1
                    continue

                is_post_exit = on_exit_line is not None and lineno > on_exit_line
                if is_post_exit:
                    if D3D12MA_EMPTY_RE.search(line):
                        post_d3d12ma_empty += 1
                    elif ERROR_LINE_RE.search(line):
                        post_other_errors += 1
                        if len(samples) < request.max_samples:
                            samples.append(f"L{lineno} [post-exit]: {line[:220]}")
                    continue

                if not ERROR_LINE_RE.search(line):
                    continue

                low = line.lower()
                matched_cat = False
                if (
                    "device_removed" in low
                    or "device_hung" in low
                    or "0x887a0006" in low
                    or "0x887a0005" in low
                ):
                    pre_counts["d3d12_device_removed_or_hung"] += 1
                    matched_cat = True
                elif "vertex" in low and ("arena" in low or "buffer" in low or "index" in low):
                    pre_counts["vertex_or_index_arena_errors"] += 1
                    matched_cat = True
                elif "d3d12" in low or "dx12" in low or "d3d12ma" in low:
                    pre_counts["d3d12_general_errors"] += 1
                    matched_cat = True
                elif "texture" in low or ".dds" in low or "bitmap" in low:
                    pre_counts["texture_load_errors"] += 1
                    matched_cat = True
                elif "material" in low or "shader" in low:
                    pre_counts["material_compile_errors"] += 1
                    matched_cat = True
                elif "flexmesh" in low or ".dae" in low or ".cdae" in low or "collada" in low:
                    pre_counts["flexmesh_or_dae_errors"] += 1
                    matched_cat = True
                elif "lua" in low:
                    pre_counts["lua_runtime_errors"] += 1
                    matched_cat = True

                if matched_cat and len(samples) < request.max_samples:
                    samples.append(f"L{lineno}: {line[:220]}")

        counters = Dx12ErrorCounters(**pre_counts)
        pre_total = sum(pre_counts.values())
        post_blocking = post_other_errors + (
            0 if request.allow_post_onexit_d3d12ma_empty else post_d3d12ma_empty
        )
        passed = pre_total == 0 and visible_mesh_warnings == 0 and post_blocking == 0

        return LevelDx12LogAuditResult(
            passed=passed,
            log_path=str(log_path),
            lines_scanned=lines_scanned,
            on_exit_line=on_exit_line,
            pre_shutdown_error_total=pre_total,
            pre_shutdown_counters=counters,
            visible_mesh_collision_warnings=visible_mesh_warnings,
            post_exit_d3d12ma_empty_count=post_d3d12ma_empty,
            post_exit_other_error_count=post_other_errors,
            part_data_peak_gb=part_data_peak_gb,
            sample_errors=samples,
        )
