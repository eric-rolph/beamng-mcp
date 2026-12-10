"""Separate one-use Blender peer-MCP handoff for level TSStatic (.dae) assets.

Deliberately decoupled from the vehicle/JBeam soft-body contract: enforces texture
provenance, semantic path rebasing (/levels/<level>/art/<asset>/), welded Colmesh-1
hygiene, nulldetail LODs, UV anisotropy ceilings, and material anti-shimmer/z-fight laws.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path
from threading import RLock
from typing import Any

from ..errors import ConflictError, NotFoundError, WorkspaceError
from ..level_qa_models import (
    LevelLintIssue,
    LevelStaticHandoff,
    LevelStaticHandoffRequest,
    LevelStaticHandoffValidation,
)
from .level_qa import DAE_NODE_ATTR_RE, ROOF_MATERIAL_KEYWORDS
from .mods import ModWorkspace, _absolute_lexical

LEVEL_STATIC_CONTRACT_VERSION = "beamng-level-static-contract-v1"
LEVEL_STATIC_SCHEMA = "beamng-level-static-handoff-v1"
HELPER_NAME = "beamng_level_static_export.py"
RUNNER_NAME = "run_level_static_export.py"
MANIFEST_NAME = "level_static.manifest.json"
SLOT_ID_RE = re.compile(r"^[a-f0-9]{32}$")
LOD_SUFFIX_RE = re.compile(r"_a\d+$|lod\d+", re.I)


def build_level_static_contract() -> dict[str, Any]:
    """Return versioned schema and rules for peer-MCP Blender TSStatic level authoring."""

    return {
        "schema": LEVEL_STATIC_CONTRACT_VERSION,
        "handoff_schema": LEVEL_STATIC_SCHEMA,
        "scope": "Separate level TSStatic (.dae) handoff; never overloaded onto vehicle JBeam",
        "required_laws": [
            "Metric Blender scene (scale_length == 1.0), Z-up, applied scale (1,1,1)",
            "Explicit non-empty source_license provenance and per-texture SHA-256 hashes",
            "Semantic path rebasing under /levels/<level_name>/art/<asset_name>/",
            "Continuous welded Colmesh-1 (0 disconnected per-triangle tetrahedra; no Visible Mesh)",
            "Multi-tier LODs + nulldetail<N> culling for static props/buildings/cliffs",
            "Steep UV anisotropy <= max_uv_anisotropy (default 2.5x)",
            "No doubleSided roof materials and no raw .png textures on active rock/foliage",
        ],
        "handoff_request_schema": LevelStaticHandoffRequest.model_json_schema(),
        "validation_result_schema": LevelStaticHandoffValidation.model_json_schema(),
    }


@dataclass(frozen=True)
class _LevelStaticBinding:
    mod_name: str
    level_name: str
    asset_name: str
    category: str
    source_license: str
    require_colmesh: bool
    require_nulldetail: bool
    max_uv_anisotropy: float
    visual_name: str
    semantic_level_art_dir: str
    expires_at: datetime
    helper_sha256: str
    runner_sha256: str


def _load_exporter_source() -> bytes:
    asset = resources.files("beamng_mcp.assets.blender").joinpath("level_static_export.py")
    return asset.read_bytes()


def _build_runner_source(
    *,
    helper_path: Path,
    config_payload: dict[str, Any],
) -> bytes:
    cfg_json = json.dumps(config_payload, indent=2, sort_keys=True)
    code = (
        "from __future__ import annotations\n"
        "import importlib.util\n"
        "import json\n"
        "from pathlib import Path\n\n"
        f"HELPER = Path({str(helper_path)!r})\n"
        f"CONFIG = json.loads({cfg_json!r})\n"
        "spec = importlib.util.spec_from_file_location('beamng_level_static_export', HELPER)\n"
        "assert spec is not None and spec.loader is not None\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "RESULT = mod.export_beamng_level_static(CONFIG)\n"
        "print(json.dumps({\n"
        "    'exported': RESULT['visual_filename'],\n"
        "    'sha256': RESULT['visual_sha256'],\n"
        "}))\n"
    )
    return code.encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class LevelStaticHandoffService:
    """Manage expiring one-use Blender handoff slots for static level TSStatic assets."""

    def __init__(self, mods: ModWorkspace) -> None:
        self._mods = mods
        self._settings = mods.settings
        self._root = _absolute_lexical(mods.root / "level_imports")
        self._bindings: dict[str, _LevelStaticBinding] = {}
        self._lock = RLock()

    def _ensure_root(self) -> None:
        self._mods._assert_no_reparse_components(self._root)
        self._root.mkdir(parents=True, exist_ok=True)
        self._mods._assert_no_reparse_components(self._root)

    def _prune_expired(self) -> int:
        now = datetime.now(UTC)
        expired = [sid for sid, b in self._bindings.items() if b.expires_at <= now]
        for sid in expired:
            self._bindings.pop(sid, None)
            slot_dir = self._root / sid
            if slot_dir.exists() and not slot_dir.is_symlink():
                shutil.rmtree(slot_dir, ignore_errors=True)
        return len(self._bindings)

    def create_handoff(self, request: LevelStaticHandoffRequest) -> LevelStaticHandoff:
        with self._lock:
            self._ensure_root()
            if self._prune_expired() >= self._settings.max_asset_staging_slots:
                raise WorkspaceError(
                    "Active level static handoff slot limit reached; validate or wait for expiry"
                )
            slot_id = uuid.uuid4().hex
            slot_dir = self._root / slot_id
            try:
                slot_dir.mkdir(parents=False, exist_ok=False)
            except FileExistsError as exc:
                raise ConflictError("Generated level handoff slot already exists") from exc
            self._mods._assert_no_reparse_components(slot_dir)

            helper_path = slot_dir / HELPER_NAME
            runner_path = slot_dir / RUNNER_NAME
            visual_name = f"{request.asset_name}.dae"
            visual_path = slot_dir / visual_name
            manifest_path = slot_dir / MANIFEST_NAME
            semantic_art_dir = f"/levels/{request.level_name}/art/{request.asset_name}"

            helper_bytes = _load_exporter_source()
            config_payload: dict[str, Any] = {
                "asset_name": request.asset_name,
                "level_name": request.level_name,
                "category": request.category,
                "object_names": list(request.object_names),
                "source_license": request.source_license,
                "semantic_level_art_dir": semantic_art_dir,
                "visual_path": str(visual_path),
                "manifest_path": str(manifest_path),
                "dae_operator": request.dae_operator,
            }
            runner_bytes = _build_runner_source(
                helper_path=helper_path, config_payload=config_payload
            )
            helper_path.write_bytes(helper_bytes)
            runner_path.write_bytes(runner_bytes)

            expires_at = datetime.now(UTC) + timedelta(
                seconds=self._settings.asset_staging_ttl_seconds
            )
            self._bindings[slot_id] = _LevelStaticBinding(
                mod_name=request.mod_name,
                level_name=request.level_name,
                asset_name=request.asset_name,
                category=request.category,
                source_license=request.source_license,
                require_colmesh=bool(request.require_colmesh),
                require_nulldetail=bool(request.require_nulldetail),
                max_uv_anisotropy=request.max_uv_anisotropy,
                visual_name=visual_name,
                semantic_level_art_dir=semantic_art_dir,
                expires_at=expires_at,
                helper_sha256=_sha256_bytes(helper_bytes),
                runner_sha256=_sha256_bytes(runner_bytes),
            )
            exec_code = f"import runpy\nrunpy.run_path({str(runner_path)!r}, run_name='__main__')\n"
            return LevelStaticHandoff(
                slot_id=slot_id,
                mod_name=request.mod_name,
                level_name=request.level_name,
                asset_name=request.asset_name,
                category=request.category,
                staging_dir=str(slot_dir),
                visual_path=str(visual_path),
                manifest_path=str(manifest_path),
                semantic_level_art_dir=semantic_art_dir,
                expires_at=expires_at,
                blender_execute_code=exec_code,
            )

    def validate_handoff(self, slot_id: str) -> LevelStaticHandoffValidation:
        if not SLOT_ID_RE.fullmatch(slot_id):
            raise WorkspaceError("slot_id must be a 32-character lowercase hex identifier")
        with self._lock:
            self._prune_expired()
            binding = self._bindings.get(slot_id)
            if binding is None:
                raise NotFoundError(f"Unknown or expired level static handoff slot: {slot_id}")
            slot_dir = self._root / slot_id
            self._mods._assert_no_reparse_components(slot_dir)

            helper_path = slot_dir / HELPER_NAME
            runner_path = slot_dir / RUNNER_NAME
            visual_path = slot_dir / binding.visual_name
            manifest_path = slot_dir / MANIFEST_NAME

            if (
                not helper_path.is_file()
                or _sha256_bytes(helper_path.read_bytes()) != binding.helper_sha256
            ):
                raise WorkspaceError("Staged exporter helper was missing or modified")
            if (
                not runner_path.is_file()
                or _sha256_bytes(runner_path.read_bytes()) != binding.runner_sha256
            ):
                raise WorkspaceError("Staged exporter runner was missing or modified")
            if not visual_path.is_file() or not manifest_path.is_file():
                raise NotFoundError(
                    "Staged .dae or level_static.manifest.json not found; "
                    "execute blender_execute_code first"
                )

            visual_bytes = visual_path.read_bytes()
            manifest_bytes = manifest_path.read_bytes()
            visual_sha = _sha256_bytes(visual_bytes)
            manifest_sha = _sha256_bytes(manifest_bytes)

            try:
                manifest = json.loads(manifest_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise WorkspaceError(f"Invalid level_static.manifest.json: {exc}") from exc
            if not isinstance(manifest, dict) or manifest.get("schema") != LEVEL_STATIC_SCHEMA:
                raise WorkspaceError("Manifest schema must be beamng-level-static-handoff-v1")

            issues: list[LevelLintIssue] = []

            if manifest.get("visual_sha256") != visual_sha:
                issues.append(
                    LevelLintIssue(
                        severity="error",
                        category="integrity",
                        path=binding.visual_name,
                        message="Manifest visual_sha256 does not match staged .dae bytes",
                    )
                )
            if (
                manifest.get("asset_name") != binding.asset_name
                or manifest.get("level_name") != binding.level_name
            ):
                issues.append(
                    LevelLintIssue(
                        severity="error",
                        category="binding_mismatch",
                        path=MANIFEST_NAME,
                        message=(
                            "Manifest asset_name/level_name does not match session slot binding"
                        ),
                    )
                )

            dae_txt = visual_bytes.decode("utf-8", errors="replace")
            dae_nodes = {m.group(1).lower() for m in DAE_NODE_ATTR_RE.finditer(dae_txt)}
            has_colmesh = any(n.startswith("colmesh") for n in dae_nodes)
            has_nulldetail = any("nulldetail" in n for n in dae_nodes)
            lod_count = sum(1 for n in dae_nodes if LOD_SUFFIX_RE.search(n))

            if binding.require_colmesh and not has_colmesh:
                issues.append(
                    LevelLintIssue(
                        severity="error",
                        category="missing_colmesh",
                        path=binding.visual_name,
                        message=(
                            "Required Colmesh-* node missing from .dae "
                            "(Visible Mesh collision risk)"
                        ),
                    )
                )
            if binding.require_nulldetail and not has_nulldetail:
                issues.append(
                    LevelLintIssue(
                        severity="error",
                        category="missing_nulldetail",
                        path=binding.visual_name,
                        message="Required nulldetail<N> culling node missing from .dae",
                    )
                )

            tetras = int(manifest.get("disconnected_colmesh_tetrahedra") or 0)
            if tetras > 0:
                issues.append(
                    LevelLintIssue(
                        severity="error",
                        category="colmesh_tetrahedra",
                        path=binding.visual_name,
                        message=(
                            f"Colmesh contains {tetras} disconnected per-triangle tetrahedra "
                            "(causes 2kHz tire-snag stalls; weld into a continuous surface)"
                        ),
                    )
                )

            max_aniso = float(manifest.get("max_uv_anisotropy") or 1.0)
            if max_aniso > binding.max_uv_anisotropy:
                issues.append(
                    LevelLintIssue(
                        severity="error",
                        category="uv_stretch",
                        path=binding.visual_name,
                        message=(
                            f"Max UV anisotropy {max_aniso:.2f}x exceeds limit "
                            f"{binding.max_uv_anisotropy:.2f}x"
                        ),
                    )
                )

            src_license = str(manifest.get("source_license") or "").strip()
            if not src_license:
                issues.append(
                    LevelLintIssue(
                        severity="error",
                        category="provenance",
                        path=MANIFEST_NAME,
                        message="Missing source_license provenance in manifest",
                    )
                )

            materials = manifest.get("materials") or []
            for mat in materials:
                if not isinstance(mat, dict):
                    continue
                mname = str(mat.get("name") or "")
                ml = mname.lower()
                if any(k in ml for k in ROOF_MATERIAL_KEYWORDS) and bool(mat.get("double_sided")):
                    issues.append(
                        LevelLintIssue(
                            severity="error",
                            category="roof_z_fighting",
                            path=MANIFEST_NAME,
                            message=(
                                f"Roof material '{mname}' is double-sided "
                                "(roof-edge z-fighting risk)"
                            ),
                        )
                    )
                if not ml.endswith("_material"):
                    issues.append(
                        LevelLintIssue(
                            severity="warning",
                            category="sim_name_collision",
                            path=MANIFEST_NAME,
                            message=(
                                f"Material '{mname}' lacks _material suffix "
                                "(Sim::createObject collision risk)"
                            ),
                        )
                    )

            textures = manifest.get("textures") or []
            for tex in textures:
                if not isinstance(tex, dict):
                    continue
                fname = str(tex.get("filename") or "")
                sem_path = str(tex.get("semantic_path") or "")
                if not sem_path.startswith(binding.semantic_level_art_dir):
                    issues.append(
                        LevelLintIssue(
                            severity="error",
                            category="path_rebasing",
                            path=fname,
                            message=(
                                f"Texture semantic_path '{sem_path}' does not rebase under "
                                f"{binding.semantic_level_art_dir}"
                            ),
                        )
                    )
                if binding.category in {"rock", "foliage"} and bool(tex.get("is_png")):
                    issues.append(
                        LevelLintIssue(
                            severity="error",
                            category="raw_png_material",
                            path=fname,
                            message=(
                                f"Uncompressed .png texture '{fname}' is disallowed for "
                                f"{binding.category} assets; convert to mipmapped .dds"
                            ),
                        )
                    )
                if not str(tex.get("sha256") or ""):
                    issues.append(
                        LevelLintIssue(
                            severity="warning",
                            category="provenance",
                            path=fname,
                            message=f"Texture '{fname}' lacks SHA-256 provenance digest",
                        )
                    )

            err_count = sum(1 for i in issues if i.severity == "error")
            return LevelStaticHandoffValidation(
                valid=(err_count == 0),
                slot_id=slot_id,
                mod_name=binding.mod_name,
                level_name=binding.level_name,
                asset_name=binding.asset_name,
                category=binding.category,
                source_license=src_license or binding.source_license,
                visual_sha256=visual_sha,
                manifest_sha256=manifest_sha,
                texture_count=len(textures),
                has_colmesh=has_colmesh,
                has_nulldetail=has_nulldetail,
                lod_node_count=lod_count,
                triangle_count=int(manifest.get("triangle_count") or 0),
                max_uv_anisotropy=round(max_aniso, 3),
                disconnected_colmesh_tetrahedra=tetras,
                issues=issues,
            )
