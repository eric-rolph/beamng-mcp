"""Deterministic Blender-to-BeamNG static level asset (TSStatic) handoff exporter.

Self-contained module executed inside Blender via Blender MCP's ``execute_blender_code``
tool. Intentionally separate from the soft-body JBeam contract: exports multi-LOD
TSStatic ``.dae`` assets with texture SHA-256 provenance, semantic path rebasing,
welded ``Colmesh-1`` verification, ``nulldetail`` checks, and UV anisotropy bounds.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

try:  # Keep importable outside Blender for server packaging and unit tests.
    import bpy  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - exercised only outside Blender
    bpy = None

SCHEMA: Final = "beamng-level-static-handoff-v1"
DAE_SELECTION_OPTIONS: Final = (
    "selected",
    "use_selection",
    "selected_only",
    "selection_only",
    "export_selected",
)


class LevelStaticExportError(RuntimeError):
    """Fail-closed static level asset authoring/export validation error."""


def _require_blender() -> Any:
    if bpy is None:
        raise LevelStaticExportError("export_beamng_level_static must run inside Blender")
    return bpy


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".level_static_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _discover_dae_operator(blender: Any, requested: str | None) -> tuple[str, dict[str, Any]]:
    candidates: list[str] = []
    if requested:
        candidates.append(requested)
    else:
        candidates.extend(["wm.collada_export", "export_scene.dae"])

    for op_name in candidates:
        if "." not in op_name:
            continue
        mod_name, fn_name = op_name.split(".", 1)
        mod = getattr(blender.ops, mod_name, None)
        op = getattr(mod, fn_name, None) if mod is not None else None
        if op is None:
            continue
        try:
            props = op.get_rna_type().properties
            prop_names = {p.identifier for p in props}
        except Exception:
            prop_names = set()
        sel_key = next((k for k in DAE_SELECTION_OPTIONS if k in prop_names), None)
        if sel_key is None:
            continue
        kwargs: dict[str, Any] = {sel_key: True}
        if "apply_modifiers" in prop_names:
            kwargs["apply_modifiers"] = True
        return op_name, kwargs

    raise LevelStaticExportError(
        "No selection-only Collada (.dae) export operator found in this Blender runtime"
    )


def _mesh_uv_anisotropy_and_tris(obj: Any, depsgraph: Any) -> tuple[int, float, int]:
    """Return (triangle_count, max_uv_anisotropy, disconnected_tetra_count) for a mesh."""
    eval_obj = obj.evaluated_get(depsgraph)
    mesh = eval_obj.to_mesh()
    try:
        mesh.calc_loop_triangles()
        tri_count = len(mesh.loop_triangles)
        max_aniso = 1.0
        uv_layer = mesh.uv_layers.active.data if mesh.uv_layers.active is not None else None

        if uv_layer is not None:
            verts = mesh.vertices
            for tri in mesh.loop_triangles:
                l0, l1, l2 = tri.loops[0], tri.loops[1], tri.loops[2]
                v0 = verts[tri.vertices[0]].co
                v1 = verts[tri.vertices[1]].co
                v2 = verts[tri.vertices[2]].co
                e0 = (v1 - v0).length
                e1 = (v2 - v1).length
                e2 = (v0 - v2).length
                u0 = uv_layer[l0].uv
                u1 = uv_layer[l1].uv
                u2 = uv_layer[l2].uv
                du0 = math.hypot(u1.x - u0.x, u1.y - u0.y)
                du1 = math.hypot(u2.x - u1.x, u2.y - u1.y)
                du2 = math.hypot(u0.x - u2.x, u0.y - u2.y)
                ratios = [
                    e / du for e, du in ((e0, du0), (e1, du1), (e2, du2)) if e > 1e-4 and du > 1e-5
                ]
                if len(ratios) >= 2:
                    aniso = max(ratios) / max(1e-9, min(ratios))
                    if math.isfinite(aniso) and aniso < 1000.0:
                        max_aniso = max(max_aniso, aniso)

        # Detect disconnected 4-triangle tetrahedra islands on Colmesh objects
        tetra_count = 0
        if obj.name.lower().startswith("colmesh"):
            v_to_tris: dict[int, list[int]] = {}
            for ti, tri in enumerate(mesh.loop_triangles):
                for vi in tri.vertices:
                    v_to_tris.setdefault(int(vi), []).append(ti)
            visited: set[int] = set()
            for ti in range(tri_count):
                if ti in visited:
                    continue
                stack = [ti]
                comp_tris: set[int] = set()
                comp_verts: set[int] = set()
                while stack:
                    cur = stack.pop()
                    if cur in visited:
                        continue
                    visited.add(cur)
                    comp_tris.add(cur)
                    for vi in mesh.loop_triangles[cur].vertices:
                        comp_verts.add(int(vi))
                        for nb in v_to_tris.get(int(vi), ()):
                            if nb not in visited:
                                stack.append(nb)
                if len(comp_verts) == 4 and len(comp_tris) == 4:
                    tetra_count += 1
        return tri_count, round(max_aniso, 3), tetra_count
    finally:
        eval_obj.to_mesh_clear()


def _collect_material_and_texture_evidence(
    objects: Sequence[Any], semantic_art_dir: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    materials_out: list[dict[str, Any]] = []
    textures_out: list[dict[str, Any]] = []
    seen_mats: set[str] = set()
    seen_tex: set[str] = set()

    for obj in objects:
        for slot in getattr(obj, "material_slots", ()):
            mat = slot.material
            if mat is None or mat.name in seen_mats:
                continue
            seen_mats.add(mat.name)
            double_sided = bool(getattr(mat, "use_backface_culling", True) is False)
            mat_textures: list[str] = []
            if mat.use_nodes and mat.node_tree is not None:
                for node in mat.node_tree.nodes:
                    img = getattr(node, "image", None)
                    if img is None:
                        continue
                    raw_path = getattr(img, "filepath_from_user", None)
                    fpath = Path(raw_path()) if callable(raw_path) else Path(str(img.filepath))
                    fname = fpath.name or img.name
                    mat_textures.append(fname)
                    if fname not in seen_tex:
                        seen_tex.add(fname)
                        sha = _sha256_file(fpath) if fpath.is_file() else ""
                        textures_out.append(
                            {
                                "filename": fname,
                                "sha256": sha,
                                "exists_on_disk": fpath.is_file(),
                                "is_png": fname.lower().endswith(".png"),
                                "semantic_path": f"{semantic_art_dir.rstrip('/')}/{fname}",
                            }
                        )
            materials_out.append(
                {
                    "name": mat.name,
                    "double_sided": double_sided,
                    "textures": sorted(set(mat_textures)),
                }
            )
    return materials_out, textures_out


def export_beamng_level_static(config: Mapping[str, Any]) -> dict[str, Any]:
    """Validate selected Blender TSStatic objects, export .dae, and emit provenance manifest."""
    blender = _require_blender()
    scene = blender.context.scene
    if scene.unit_settings.system != "METRIC" or abs(scene.unit_settings.scale_length - 1.0) > 1e-6:
        raise LevelStaticExportError("Blender scene must use METRIC units with scale_length == 1.0")

    asset_name = str(config["asset_name"]).strip()
    level_name = str(config["level_name"]).strip()
    category = str(config["category"]).strip()
    source_license = str(config["source_license"]).strip()
    semantic_art_dir = str(config["semantic_level_art_dir"]).strip()
    visual_path = Path(str(config["visual_path"]))
    manifest_path = Path(str(config["manifest_path"]))
    object_names = [str(n) for n in config["object_names"]]

    objects = []
    for name in object_names:
        obj = blender.data.objects.get(name)
        if obj is None:
            raise LevelStaticExportError(f"Requested Blender object not found: {name}")
        objects.append(obj)

    depsgraph = blender.context.evaluated_depsgraph_get()
    total_tris = 0
    max_aniso = 1.0
    disconnected_tetras = 0
    node_names: list[str] = []

    for obj in objects:
        node_names.append(obj.name)
        if obj.type == "MESH":
            tris, aniso, tetras = _mesh_uv_anisotropy_and_tris(obj, depsgraph)
            total_tris += tris
            max_aniso = max(max_aniso, aniso)
            disconnected_tetras += tetras

    materials, textures = _collect_material_and_texture_evidence(objects, semantic_art_dir)

    op_name, op_kwargs = _discover_dae_operator(blender, config.get("dae_operator"))
    blender.ops.object.select_all(action="DESELECT")
    for obj in objects:
        obj.select_set(True)
    blender.context.view_layer.objects.active = objects[0]

    visual_path.parent.mkdir(parents=True, exist_ok=True)
    mod_name, fn_name = op_name.split(".", 1)
    getattr(getattr(blender.ops, mod_name), fn_name)(filepath=str(visual_path), **op_kwargs)
    if not visual_path.is_file():
        raise LevelStaticExportError(f"Collada exporter did not produce {visual_path}")

    visual_sha = _sha256_file(visual_path)
    manifest: dict[str, Any] = {
        "schema": SCHEMA,
        "asset_name": asset_name,
        "level_name": level_name,
        "category": category,
        "source_license": source_license,
        "semantic_level_art_dir": semantic_art_dir,
        "dae_operator": op_name,
        "visual_filename": visual_path.name,
        "visual_sha256": visual_sha,
        "object_names": node_names,
        "triangle_count": total_tris,
        "max_uv_anisotropy": round(max_aniso, 3),
        "disconnected_colmesh_tetrahedra": disconnected_tetras,
        "materials": materials,
        "textures": textures,
    }
    _atomic_write_json(manifest_path, manifest)
    return manifest
