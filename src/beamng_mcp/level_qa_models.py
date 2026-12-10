"""Typed read-only contracts for offline BeamNG level, terrain, forest, and DX12 log QA."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from .native_models import NativeQuaternion, NativeVector

MOD_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
ASSET_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
SLOT_ID_RE = re.compile(r"^[a-f0-9]{32}$")
BOOKMARK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
ARCHIVE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RELATIVE_AUDIT_RE = re.compile(r"^[A-Za-z0-9._/@ -]{1,256}$")


class LevelQAModel(BaseModel):
    """Strict read-only model matching beamng-mcp's extra-forbid schema contract."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class LevelTarget(LevelQAModel):
    """Path-confined selector for a read-only level directory or ZIP archive."""

    source: Literal[
        "workspace_mod",
        "workspace_artifact",
        "installed_mod_zip",
        "audit_root",
    ] = "workspace_mod"
    name: str = Field(
        min_length=1,
        max_length=256,
        description=(
            "Mod name for workspace_mod, filename for workspace_artifact/installed_mod_zip, "
            "or relative path inside workspace.allowed_audit_roots[root_index] for audit_root"
        ),
    )
    root_index: int = Field(default=0, ge=0, le=31)

    @model_validator(mode="after")
    def validate_target_name(self) -> LevelTarget:
        val = self.name
        if val != val.strip() or "\x00" in val or ".." in val:
            raise ValueError("level target name contains disallowed whitespace or traversal")
        if self.source == "workspace_mod":
            if not MOD_NAME_RE.match(val):
                raise ValueError("workspace_mod name must match ^[a-z][a-z0-9_-]{0,63}$")
        elif self.source in {"workspace_artifact", "installed_mod_zip"}:
            if "/" in val or "\\" in val or not ARCHIVE_NAME_RE.match(val):
                raise ValueError(
                    f"{self.source} name must be a plain filename without directory separators"
                )
            if self.source == "installed_mod_zip" and not val.lower().endswith(".zip"):
                raise ValueError("installed_mod_zip name must end with .zip")
        elif self.source == "audit_root":
            if val.startswith(("/", "\\")) or ":" in val or not RELATIVE_AUDIT_RE.match(val):
                raise ValueError(
                    "audit_root name must be a safe relative path without drive letters"
                )
        return self


class LevelTerAuditRequest(LevelQAModel):
    """Audit a Torque3D v9 .ter heightfield and DecalRoad physics offline."""

    target: LevelTarget
    max_roads: int = Field(default=50, ge=1, le=500)
    road_names: list[str] = Field(default_factory=list, max_length=200)
    max_spike_m: float = Field(default=0.35, gt=0.0, le=5.0)
    max_p95_cross_deg: float = Field(default=12.0, gt=0.0, le=45.0)
    max_hover_p95_m: float = Field(default=1.5, gt=0.0, le=20.0)
    include_hidden_roads: StrictBool = False

    @field_validator("road_names")
    @classmethod
    def validate_road_names(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in values:
            text = item.strip()
            if not text or len(text) > 160:
                raise ValueError("each road name must be 1..160 non-empty characters")
            cleaned.append(text)
        return cleaned


class RoadAuditSummary(LevelQAModel):
    name: str
    material: str
    passed: bool
    length_m: float
    width_m: float
    max_spike_m: float
    p95_cross_deg: float
    hover_p95_m: float
    max_grade_deg: float
    flank_slope_p95_deg: float
    start_xyz: tuple[float, float, float]
    failing_checks: list[str] = Field(default_factory=list)


class LevelTerAuditResult(LevelQAModel):
    passed: bool
    target_label: str
    level_name: str
    terrain_file: str
    ter_version: int
    size_x: int
    size_y: int
    square_size_m: float
    max_height_m: float
    origin_xyz: tuple[float, float, float]
    material_count: int
    material_names: list[str] = Field(default_factory=list)
    elevation_min_m: float
    elevation_max_m: float
    active_cell_pct: float
    drivable_roads_total: int
    audited_roads_count: int
    passing_roads_count: int
    failing_roads_count: int
    mean_max_spike_m: float
    mean_p95_cross_deg: float
    mean_hover_p95_m: float
    protected_structures_count: int
    worst_roads: list[RoadAuditSummary] = Field(default_factory=list)


class LevelForestContactAuditRequest(LevelQAModel):
    """Audit forest4.json prop contact against terrain and optional reference terrain deltas."""

    target: LevelTarget
    reference: LevelTarget | None = None
    tolerance_m: float = Field(default=0.05, gt=0.0, le=2.0)
    severe_float_m: float = Field(default=1.5, gt=0.1, le=25.0)
    structure_overlap_margin_m: float = Field(default=0.0, ge=0.0, le=5.0)
    check_structure_tree_overlaps: StrictBool = True


class ForestDriftTypeCount(LevelQAModel):
    brush_type: str
    count: int


class LevelForestContactAuditResult(LevelQAModel):
    passed: bool
    target_label: str
    forest_files_checked: int
    total_items: int
    checked_on_modified_cells: int
    drifted_over_tol: int
    drifted_over_30cm: int
    max_residual_drift_m: float
    severe_floaters_count: int
    structure_tree_overlap_count: int
    integrity_flags: list[str] = Field(default_factory=list)
    top_drifted_types: list[ForestDriftTypeCount] = Field(default_factory=list)


class LevelAssetLintRequest(LevelQAModel):
    """Run fast offline BeamNG level asset, material, shimmer, LOD, and bloat lint."""

    target: LevelTarget
    include_prune_estimate: StrictBool = False
    max_issues: int = Field(default=100, ge=1, le=500)


class LevelLintIssue(LevelQAModel):
    severity: Literal["error", "warning"]
    category: str
    path: str | None = None
    message: str


class LevelAssetLintResult(LevelQAModel):
    passed: bool
    target_label: str
    is_zip: bool
    files_scanned: int
    error_count: int
    warning_count: int
    zip_compression_ok: bool
    compressed_media_count: int
    missing_refs_count: int
    raw_png_material_count: int
    roof_doublesided_count: int
    foliage_shimmer_count: int
    sim_name_collision_count: int
    missing_lod_or_colmesh_dae_count: int
    unreferenced_files_count: int | None = None
    unreferenced_mb: float | None = None
    issues: list[LevelLintIssue] = Field(default_factory=list)


class LevelDx12LogAuditRequest(LevelQAModel):
    """Audit beamng.log DX12 pre-shutdown errors, Visible Mesh warnings, and teardown notices."""

    source: Literal["user_folder", "audit_root"] = "user_folder"
    log_name: str = Field(
        default="beamng.log",
        min_length=1,
        max_length=256,
        description="Log filename in BeamNG user folder, or relative .log path inside audit_root",
    )
    root_index: int = Field(default=0, ge=0, le=31)
    allow_post_onexit_d3d12ma_empty: StrictBool = True
    max_samples: int = Field(default=25, ge=1, le=100)

    @model_validator(mode="after")
    def validate_log_name(self) -> LevelDx12LogAuditRequest:
        val = self.log_name
        if val != val.strip() or "\x00" in val or ".." in val:
            raise ValueError("log_name contains disallowed whitespace or traversal")
        if not val.lower().endswith(".log"):
            raise ValueError("log_name must end with .log")
        if self.source == "user_folder":
            if "/" in val or "\\" in val or not ARCHIVE_NAME_RE.match(val):
                raise ValueError("user_folder log_name must be a plain filename")
        elif val.startswith(("/", "\\")) or ":" in val or not RELATIVE_AUDIT_RE.match(val):
            raise ValueError("audit_root log_name must be a safe relative path")
        return self


class Dx12ErrorCounters(LevelQAModel):
    d3d12_device_removed_or_hung: int = 0
    d3d12_general_errors: int = 0
    vertex_or_index_arena_errors: int = 0
    texture_load_errors: int = 0
    material_compile_errors: int = 0
    flexmesh_or_dae_errors: int = 0
    lua_runtime_errors: int = 0


class LevelDx12LogAuditResult(LevelQAModel):
    passed: bool
    log_path: str
    lines_scanned: int
    on_exit_line: int | None = None
    pre_shutdown_error_total: int
    pre_shutdown_counters: Dx12ErrorCounters
    visible_mesh_collision_warnings: int
    post_exit_d3d12ma_empty_count: int
    post_exit_other_error_count: int
    part_data_peak_gb: float | None = None
    sample_errors: list[str] = Field(default_factory=list)


class FrameCVMetrics(LevelQAModel):
    """Fast deterministic Rule 18 CG-tell pre-screen for a captured image."""

    width: int
    height: int
    mean_luma: float
    p95_luma: float
    clipped_pct: float
    void_slit_pct: float
    neon_orange_pct: float
    flat_midtone_pct: float
    anomaly_score: float
    cv_flags: list[str] = Field(default_factory=list)


class NativeBookmarkPose(LevelQAModel):
    """One camera bookmark using either look_at target or explicit unit quaternion."""

    id: str = Field(min_length=1, max_length=64, pattern=BOOKMARK_ID_RE.pattern)
    pos: NativeVector
    look_at: NativeVector | None = None
    rot: NativeQuaternion | None = None
    fov: float = Field(default=70.0, ge=15.0, le=120.0)

    @model_validator(mode="after")
    def require_orientation(self) -> NativeBookmarkPose:
        if (self.look_at is None) == (self.rot is None):
            raise ValueError("Supply exactly one of look_at or rot for a camera bookmark")
        if self.look_at is not None:
            dx = self.look_at.x - self.pos.x
            dy = self.look_at.y - self.pos.y
            dz = self.look_at.z - self.pos.z
            if dx * dx + dy * dy + dz * dz < 1e-6:
                raise ValueError("look_at must be distinct from pos")
        return self


class NativeCaptureBookmarksRequest(LevelQAModel):
    """Capture dual-lighting screenshots across bounded camera bookmarks via official MCP."""

    bookmarks: list[NativeBookmarkPose] = Field(min_length=1, max_length=16)
    tod_values: list[float] = Field(
        default_factory=lambda: [0.995, 0.795], min_length=1, max_length=4
    )
    screenshot_scale: float = Field(default=0.5, ge=0.1, le=1.0)
    settle_ms: int = Field(default=180, ge=0, le=3000)
    max_poll_attempts: int = Field(default=8, ge=1, le=20)
    hide_ui: StrictBool = True
    build_contact_sheet: StrictBool = True
    capture_label: str = Field(
        default="bookmarks", min_length=1, max_length=48, pattern=BOOKMARK_ID_RE.pattern
    )

    @field_validator("tod_values")
    @classmethod
    def validate_tod_values(cls, values: list[float]) -> list[float]:
        for v in values:
            if not 0.0 <= v <= 1.0:
                raise ValueError("Each tod_values entry must be within [0.0, 1.0]")
        return values


class CapturedBookmarkFrame(LevelQAModel):
    bookmark_id: str
    tod: float
    image_path: str
    sha256: str
    cv: FrameCVMetrics


class NativeCaptureBookmarksResult(LevelQAModel):
    capture_id: str
    output_dir: str
    contact_sheet_path: str | None = None
    frames_captured: int
    flagged_frames_count: int
    frames: list[CapturedBookmarkFrame] = Field(default_factory=list)


class NormalizedROI(LevelQAModel):
    """Normalized [0..1] image crop region for motion/flow analysis."""

    x0: float = Field(default=0.0, ge=0.0, le=0.95)
    y0: float = Field(default=0.0, ge=0.0, le=0.95)
    x1: float = Field(default=1.0, ge=0.05, le=1.0)
    y1: float = Field(default=1.0, ge=0.05, le=1.0)

    @model_validator(mode="after")
    def validate_box(self) -> NormalizedROI:
        if self.x1 <= self.x0 + 0.04 or self.y1 <= self.y0 + 0.04:
            raise ValueError("ROI must have width and height >= 0.05")
        return self


class NativeVisualMotionAuditRequest(LevelQAModel):
    """Locked static-camera multi-frame shimmer (PASS_CALM) or waterfall flow-direction audit."""

    mode: Literal["shimmer", "waterfall_flow"]
    pose: NativeBookmarkPose
    tod: float | None = Field(default=0.995, ge=0.0, le=1.0)
    frame_count: int = Field(default=12, ge=4, le=30)
    interval_ms: int = Field(default=120, ge=20, le=1000)
    screenshot_scale: float = Field(default=0.5, ge=0.1, le=1.0)
    max_poll_attempts: int = Field(default=8, ge=1, le=20)
    hide_ui: StrictBool = True
    roi: NormalizedROI = Field(default_factory=NormalizedROI)
    pixel_delta_threshold: float = Field(default=10.0, ge=1.0, le=80.0)
    max_hot_pixel_pct: float = Field(default=0.75, gt=0.0, le=50.0)
    min_downward_fraction: float = Field(default=0.70, ge=0.1, le=1.0)


class NativeVisualMotionAuditResult(LevelQAModel):
    passed: bool
    mode: Literal["shimmer", "waterfall_flow"]
    verdict: str
    audit_id: str
    output_dir: str
    strip_image_path: str | None = None
    frames_captured: int
    hot_pixel_pct: float | None = None
    mean_temporal_delta: float | None = None
    downward_fraction: float | None = None
    upward_fraction: float | None = None
    median_down_px_per_frame: float | None = None
    active_flow_blocks: int | None = None


class ArtifactImageRef(LevelQAModel):
    """Confined reference to an image inside workspace artifacts or allowed_audit_roots."""

    source: Literal["workspace_artifact", "audit_root"] = "workspace_artifact"
    rel_path: str = Field(min_length=1, max_length=256)
    root_index: int = Field(default=0, ge=0, le=31)

    @model_validator(mode="after")
    def validate_image_path(self) -> ArtifactImageRef:
        val = self.rel_path
        if (
            val != val.strip()
            or "\x00" in val
            or ".." in val
            or val.startswith(("/", "\\"))
            or ":" in val
            or not RELATIVE_AUDIT_RE.match(val)
        ):
            raise ValueError("rel_path must be a safe relative image path")
        if not val.lower().endswith((".png", ".jpg", ".jpeg")):
            raise ValueError("rel_path must end with .png, .jpg, or .jpeg")
        return self


class LevelVisualABCompareRequest(LevelQAModel):
    """Compare before/after images and emit synced side-by-side + split-wipe HTML review."""

    before: ArtifactImageRef
    after: ArtifactImageRef
    case_id: str = Field(
        default="comparison", min_length=1, max_length=64, pattern=BOOKMARK_ID_RE.pattern
    )
    blind: StrictBool = False
    seed: int = Field(default=42, ge=0, le=2_147_483_647)
    min_ssim_threshold: float = Field(default=0.0, ge=0.0, le=1.0)
    build_html_wipe: StrictBool = True


class LevelVisualABCompareResult(LevelQAModel):
    review_id: str
    case_id: str
    ssim: float
    mean_abs_diff: float
    p95_abs_diff: float
    luma_delta: float
    meets_ssim_threshold: bool
    blind: bool
    side_by_side_path: str
    html_review_path: str | None = None
    sealed_key_path: str | None = None
    before_cv: FrameCVMetrics
    after_cv: FrameCVMetrics


class LevelStaticHandoffRequest(LevelQAModel):
    """Create a one-use Blender peer-MCP inbox for a static level TSStatic (.dae) asset."""

    mod_name: str = Field(min_length=1, max_length=64, pattern=MOD_NAME_RE.pattern)
    level_name: str = Field(min_length=1, max_length=64, pattern=MOD_NAME_RE.pattern)
    asset_name: str = Field(min_length=1, max_length=64, pattern=ASSET_NAME_RE.pattern)
    category: Literal["architecture", "rock", "foliage", "prop", "road_surface"] = "architecture"
    object_names: list[str] = Field(min_length=1, max_length=64)
    source_license: str = Field(min_length=3, max_length=256)
    require_colmesh: StrictBool = True
    require_nulldetail: StrictBool = True
    max_uv_anisotropy: float = Field(default=2.5, ge=1.0, le=10.0)
    dae_operator: str | None = Field(default=None, min_length=3, max_length=128)

    @field_validator("object_names")
    @classmethod
    def validate_objects(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for obj in values:
            text = obj.strip()
            if not text or len(text) > 128 or "\x00" in text:
                raise ValueError("object_names must contain non-empty Blender object names")
            cleaned.append(text)
        return cleaned


class LevelStaticHandoff(LevelQAModel):
    schema_version: Literal["beamng-level-static-handoff-v1"] = "beamng-level-static-handoff-v1"
    slot_id: str = Field(pattern=SLOT_ID_RE.pattern)
    mod_name: str
    level_name: str
    asset_name: str
    category: str
    staging_dir: str
    visual_path: str
    manifest_path: str
    semantic_level_art_dir: str
    expires_at: datetime
    blender_execute_code: str


class LevelStaticHandoffValidation(LevelQAModel):
    valid: bool
    slot_id: str
    mod_name: str
    level_name: str
    asset_name: str
    category: str
    source_license: str
    visual_sha256: str
    manifest_sha256: str
    texture_count: int
    has_colmesh: bool
    has_nulldetail: bool
    lod_node_count: int
    triangle_count: int
    max_uv_anisotropy: float
    disconnected_colmesh_tetrahedra: int
    issues: list[LevelLintIssue] = Field(default_factory=list)
