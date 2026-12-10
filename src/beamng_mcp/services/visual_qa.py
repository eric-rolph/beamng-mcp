"""Live native visual QA capture, shimmer/flow motion audits, and offline A/B comparison."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import io
import json
import math
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray
from PIL import Image, ImageDraw

from ..adapters.native_mcp import NativeMCPClient, NativeMCPError
from ..config import Settings
from ..errors import NotFoundError, WorkspaceError
from ..level_qa_models import (
    ArtifactImageRef,
    CapturedBookmarkFrame,
    FrameCVMetrics,
    LevelVisualABCompareRequest,
    LevelVisualABCompareResult,
    NativeBookmarkPose,
    NativeCaptureBookmarksRequest,
    NativeCaptureBookmarksResult,
    NativeVisualMotionAuditRequest,
    NativeVisualMotionAuditResult,
)
from ..native_models import (
    NativeFreeCamera,
    NativeQuaternion,
    NativeSnapshot,
    NativeTimeOfDay,
    NativeUIVisibility,
    NativeVector,
)
from .level_qa import _check_contained
from .mods import ModWorkspace


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def quat_from_look_at(pos: NativeVector, look_at: NativeVector) -> NativeQuaternion:
    """Compute a BeamNG Z-up, +Y-forward unit quaternion looking from pos toward look_at."""
    fwd = np.array([look_at.x - pos.x, look_at.y - pos.y, look_at.z - pos.z], dtype=np.float64)
    norm = float(np.linalg.norm(fwd))
    if norm < 1e-6:
        return NativeQuaternion(x=0.0, y=0.0, z=0.0, w=1.0)
    y_axis = fwd / norm

    world_up = np.array([0.0, 0.0, 1.0], dtype=np.float64)
    if abs(float(np.dot(y_axis, world_up))) > 0.995:
        world_up = np.array([0.0, 1.0, 0.0], dtype=np.float64)

    x_axis = np.cross(y_axis, world_up)
    x_axis /= max(1e-9, float(np.linalg.norm(x_axis)))
    z_axis = np.cross(x_axis, y_axis)
    z_axis /= max(1e-9, float(np.linalg.norm(z_axis)))

    # Rotation matrix columns = [x_axis, y_axis, z_axis]
    m00, m01, m02 = float(x_axis[0]), float(y_axis[0]), float(z_axis[0])
    m10, m11, m12 = float(x_axis[1]), float(y_axis[1]), float(z_axis[1])
    m20, m21, m22 = float(x_axis[2]), float(y_axis[2]), float(z_axis[2])

    trace = m00 + m11 + m22
    if trace > 0.0:
        s = math.sqrt(trace + 1.0) * 2.0
        qw = 0.25 * s
        qx = (m21 - m12) / s
        qy = (m02 - m20) / s
        qz = (m10 - m01) / s
    elif m00 > m11 and m00 > m22:
        s = math.sqrt(1.0 + m00 - m11 - m22) * 2.0
        qw = (m21 - m12) / s
        qx = 0.25 * s
        qy = (m01 + m10) / s
        qz = (m02 + m20) / s
    elif m11 > m22:
        s = math.sqrt(1.0 + m11 - m00 - m22) * 2.0
        qw = (m02 - m20) / s
        qx = (m01 + m10) / s
        qy = 0.25 * s
        qz = (m12 + m21) / s
    else:
        s = math.sqrt(1.0 + m22 - m00 - m11) * 2.0
        qw = (m10 - m01) / s
        qx = (m02 + m20) / s
        qy = (m12 + m21) / s
        qz = 0.25 * s

    qnorm = max(1e-12, math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw))
    return NativeQuaternion(
        x=round(qx / qnorm, 6),
        y=round(qy / qnorm, 6),
        z=round(qz / qnorm, 6),
        w=round(qw / qnorm, 6),
    )


def analyze_rgb_cv(image: Image.Image) -> FrameCVMetrics:
    """Fast deterministic Rule 18 CG-tell pre-screen on an RGB PIL image."""
    rgb = image.convert("RGB")
    orig_w, orig_h = rgb.size
    if orig_w > 640:
        new_h = max(1, round(orig_h * (640.0 / orig_w)))
        rgb = rgb.resize((640, new_h), Image.Resampling.BILINEAR)
    arr = np.asarray(rgb, dtype=np.float32)

    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b

    clipped_pct = float(np.mean(luma > 242.0) * 100.0)
    mean_luma = float(np.mean(luma))
    p95_luma = float(np.percentile(luma, 95))

    h, w = luma.shape
    crop = luma[
        int(h * 0.08) : max(int(h * 0.08) + 1, int(h * 0.92)),
        int(w * 0.04) : max(int(w * 0.04) + 1, int(w * 0.96)),
    ]
    dark_mask = crop < 8.0
    gy = np.abs(np.diff(crop, axis=0, prepend=crop[:1, :]))
    slit_pct = float(np.mean(dark_mask & (gy > 35.0)) * 100.0)

    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    sat = np.where(mx > 1.0, (mx - mn) / np.maximum(mx, 1.0), 0.0)
    neon_orange_pct = float(np.mean((sat > 0.78) & (r > 180.0) & (g > 70.0) & (b < 60.0)) * 100.0)

    dx = np.abs(np.diff(luma, axis=1, prepend=luma[:, :1]))
    dy = np.abs(np.diff(luma, axis=0, prepend=luma[:1, :]))
    flat_midtone_pct = float(np.mean(((dx + dy) < 2.5) & (luma > 35.0) & (luma < 225.0)) * 100.0)

    flags: list[str] = []
    score = 0.0
    if clipped_pct > 6.0:
        flags.append(f"clipped_highlights({clipped_pct:.1f}%)")
        score += min(3.0, clipped_pct / 4.0)
    if slit_pct > 0.35:
        flags.append(f"sharp_black_void_slits({slit_pct:.2f}%)")
        score += min(3.0, slit_pct * 3.0)
    if neon_orange_pct > 0.6:
        flags.append(f"neon_orange_blob({neon_orange_pct:.2f}%)")
        score += min(3.0, neon_orange_pct * 2.0)
    if flat_midtone_pct > 45.0:
        flags.append(f"large_flat_untextured_regions({flat_midtone_pct:.1f}%)")
        score += min(2.0, (flat_midtone_pct - 40.0) / 15.0)

    return FrameCVMetrics(
        width=orig_w,
        height=orig_h,
        mean_luma=round(mean_luma, 1),
        p95_luma=round(p95_luma, 1),
        clipped_pct=round(clipped_pct, 2),
        void_slit_pct=round(slit_pct, 3),
        neon_orange_pct=round(neon_orange_pct, 2),
        flat_midtone_pct=round(flat_midtone_pct, 1),
        anomaly_score=round(score, 2),
        cv_flags=flags,
    )


def compute_shimmer_metrics(
    frames_luma: list[NDArray[np.float32]], *, pixel_delta_threshold: float
) -> tuple[float, float]:
    """Compute second-derivative temporal flicker hot_pixel_pct and mean delta."""
    if len(frames_luma) < 3:
        return 0.0, 0.0
    stack = np.stack(frames_luma, axis=0)
    # Second temporal derivative isolates alternating flicker (frame-to-frame sparkle)
    d2 = np.abs(stack[2:] - 2.0 * stack[1:-1] + stack[:-2]) * 0.5
    max_d2 = np.max(d2, axis=0)
    hot_pct = float(np.mean(max_d2 > pixel_delta_threshold) * 100.0)
    mean_delta = float(np.mean(d2))
    return round(hot_pct, 4), round(mean_delta, 4)


def compute_vertical_flow_metrics(
    frames_luma: list[NDArray[np.float32]],
    *,
    max_shift_px: int = 10,
    grid_n: int = 8,
) -> tuple[float, float, float, int]:
    """Pure-NumPy block-matching vertical flow estimator (+dy = downward in image coordinates).

    Returns (downward_fraction, upward_fraction, median_down_px_per_frame, active_block_count).
    """
    if len(frames_luma) < 2:
        return 0.0, 0.0, 0.0, 0
    h, w = frames_luma[0].shape
    bh = max(8, (h - 2 * max_shift_px) // grid_n)
    bw = max(8, w // grid_n)
    if h <= 2 * max_shift_px + bh:
        return 0.0, 0.0, 0.0, 0

    dys: list[float] = []
    for idx in range(len(frames_luma) - 1):
        f0 = frames_luma[idx]
        f1 = frames_luma[idx + 1]
        for gy in range(grid_n):
            y0 = max_shift_px + gy * bh
            y1 = y0 + bh
            if y1 + max_shift_px > h:
                break
            for gx in range(grid_n):
                x0 = gx * bw
                x1 = min(w, x0 + bw)
                if x1 - x0 < 6:
                    continue
                patch = f0[y0:y1, x0:x1]
                # Skip featureless uniform sky/shadow blocks
                if float(np.std(patch)) < 4.0:
                    continue
                best_dy = 0
                best_err = float("inf")
                zero_err = float(np.mean(np.abs(f1[y0:y1, x0:x1] - patch)))
                for dy in range(-max_shift_px, max_shift_px + 1):
                    cand = f1[y0 + dy : y1 + dy, x0:x1]
                    err = float(np.mean(np.abs(cand - patch)))
                    if err < best_err:
                        best_err = err
                        best_dy = dy
                # Count block as active flow only if non-zero shift beats static noticeably
                if best_dy != 0 and best_err < zero_err * 0.92:
                    dys.append(float(best_dy))

    if not dys:
        return 0.0, 0.0, 0.0, 0
    arr = np.asarray(dys, dtype=np.float64)
    down_frac = float(np.mean(arr > 0.0))
    up_frac = float(np.mean(arr < 0.0))
    med_down = float(np.median(arr))
    return round(down_frac, 4), round(up_frac, 4), round(med_down, 3), len(dys)


def compute_global_ssim(a_luma: NDArray[np.float32], b_luma: NDArray[np.float32]) -> float:
    """Compute tiled luminance SSIM in pure NumPy (range [-1, 1], typically [0, 1])."""
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    h, w = a_luma.shape
    tile = 16
    scores: list[float] = []
    for y in range(0, h - tile + 1, tile):
        for x in range(0, w - tile + 1, tile):
            pa = a_luma[y : y + tile, x : x + tile]
            pb = b_luma[y : y + tile, x : x + tile]
            mu_a = float(np.mean(pa))
            mu_b = float(np.mean(pb))
            va = float(np.var(pa))
            vb = float(np.var(pb))
            cov = float(np.mean((pa - mu_a) * (pb - mu_b)))
            num = (2.0 * mu_a * mu_b + c1) * (2.0 * cov + c2)
            den = (mu_a * mu_a + mu_b * mu_b + c1) * (va + vb + c2)
            scores.append(num / max(1e-9, den))
    if not scores:
        mu_a, mu_b = float(np.mean(a_luma)), float(np.mean(b_luma))
        va, vb = float(np.var(a_luma)), float(np.var(b_luma))
        cov = float(np.mean((a_luma - mu_a) * (b_luma - mu_b)))
        return round(
            ((2.0 * mu_a * mu_b + c1) * (2.0 * cov + c2))
            / max(1e-9, (mu_a * mu_a + mu_b * mu_b + c1) * (va + vb + c2)),
            4,
        )
    return round(float(np.mean(scores)), 4)


def _build_contact_sheet(
    items: list[tuple[str, Image.Image]], *, cols: int = 2, thumb_w: int = 640
) -> Image.Image:
    if not items:
        return Image.new("RGB", (640, 360), (15, 23, 42))
    thumbs: list[tuple[str, Image.Image]] = []
    max_h = 1
    for label, im in items:
        rgb = im.convert("RGB")
        h = max(1, round(rgb.height * (thumb_w / max(1, rgb.width))))
        resized = rgb.resize((thumb_w, h), Image.Resampling.BILINEAR)
        max_h = max(max_h, h)
        thumbs.append((label, resized))

    banner_h = 28
    cell_h = max_h + banner_h
    rows = math.ceil(len(thumbs) / cols)
    sheet = Image.new("RGB", (cols * thumb_w, rows * cell_h), (15, 23, 42))
    draw = ImageDraw.Draw(sheet)
    for idx, (label, img) in enumerate(thumbs):
        r_i, c_i = divmod(idx, cols)
        x0 = c_i * thumb_w
        y0 = r_i * cell_h
        draw.rectangle([x0, y0, x0 + thumb_w, y0 + banner_h], fill=(30, 41, 59))
        draw.text((x0 + 10, y0 + 7), label[:78], fill=(241, 245, 249))
        sheet.paste(img, (x0, y0 + banner_h))
    return sheet


def _render_html_wipe(
    *,
    case_id: str,
    left_rel: str,
    right_rel: str,
    left_label: str,
    right_label: str,
    blind: bool,
) -> str:
    esc_case = html.escape(case_id)
    esc_l = html.escape(left_label)
    esc_r = html.escape(right_label)
    badge = "BLIND A/B MODE" if blind else "UNBLINDED INSPECTION"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>BeamNG Visual A/B — {esc_case}</title>
<style>
body{{margin:0;background:#0b1120;color:#f3f4f6;font-family:system-ui,sans-serif;padding:18px}}
.wrap{{max-width:1280px;margin:0 auto}}
.head{{display:flex;justify-content:space-between;align-items:center;margin-bottom:12px}}
.badge{{font-size:.78rem;padding:4px 10px;border-radius:999px;background:#1e293b;color:#38bdf8}}
.stage{{position:relative;overflow:hidden;border-radius:8px;
  border:1px solid #334155;background:#000}}
.stage img{{width:100%;display:block}}
.ov{{position:absolute;inset:0;clip-path:inset(0 50% 0 0)}}
.bar{{position:absolute;top:0;bottom:0;left:50%;width:2px;background:#38bdf8}}
.tag{{position:absolute;top:8px;padding:4px 10px;background:rgba(15,23,42,.85);
  border-radius:6px;font-size:.82rem;font-weight:600}}
.tl{{left:8px}}.tr{{right:8px}}
.ctrl{{display:flex;gap:12px;align-items:center;margin-top:12px}}
input[type=range]{{flex:1}}
</style></head><body><div class="wrap">
<div class="head"><h2>{esc_case}</h2><span class="badge">{badge}</span></div>
<div class="stage">
  <img src="{html.escape(right_rel)}" alt="{esc_r}">
  <div class="ov" id="ov"><img src="{html.escape(left_rel)}" alt="{esc_l}"></div>
  <div class="bar" id="bar"></div>
  <span class="tag tl">{esc_l}</span><span class="tag tr">{esc_r}</span>
</div>
<div class="ctrl"><span>{esc_l}</span>
  <input id="rng" type="range" min="0" max="100" value="50">
<span>{esc_r}</span></div>
</div><script>
const r=document.getElementById('rng');
const o=document.getElementById('ov'),b=document.getElementById('bar');
r.oninput=()=>{{const v=r.value;o.style.clipPath=`inset(0 ${{100-v}}% 0 0)`;b.style.left=v+'%';}};
</script></body></html>
"""


class NativeVisualQAService:
    """Orchestrates live native visual QA captures and artifact-confined A/B comparisons."""

    def __init__(self, settings: Settings, native: NativeMCPClient, mods: ModWorkspace) -> None:
        self._settings = settings
        self._native = native
        self._mods = mods

    def _resolve_artifact_image(self, ref: ArtifactImageRef) -> Path:
        if ref.source == "workspace_artifact":
            root = self._mods.artifacts.resolve()
            return _check_contained(root, root / ref.rel_path)
        roots = self._settings.workspace.allowed_audit_roots
        if ref.root_index >= len(roots):
            raise WorkspaceError(
                f"workspace.allowed_audit_roots does not have index {ref.root_index}"
            )
        base = roots[ref.root_index].expanduser().resolve()
        return _check_contained(base, base / ref.rel_path)

    async def _poll_native_screenshot(
        self, *, scale: float, max_attempts: int
    ) -> tuple[bytes, Image.Image]:
        for _ in range(max_attempts):
            content = await self._native.screenshot(scale)
            for item in content:
                if item.get("type") == "image" and isinstance(item.get("data"), str):
                    raw = base64.b64decode(item["data"])
                    img = Image.open(io.BytesIO(raw)).convert("RGB")
                    return raw, img
            await asyncio.sleep(0.15)
        raise NativeMCPError(
            f"Official BeamNG screenshot remained pending after {max_attempts} polls"
        )

    @staticmethod
    def _pose_to_free_camera(pose: NativeBookmarkPose) -> NativeFreeCamera:
        rot = pose.rot if pose.rot is not None else quat_from_look_at(pose.pos, pose.look_at)  # type: ignore[arg-type]
        return NativeFreeCamera(action="set_free_camera", pos=pose.pos, rot=rot, fov=pose.fov)

    async def capture_bookmarks(
        self, request: NativeCaptureBookmarksRequest
    ) -> NativeCaptureBookmarksResult:
        self._mods.ensure()
        capture_id = f"{request.capture_label}_{uuid.uuid4().hex[:10]}"
        out_dir = (self._mods.artifacts / "captures" / capture_id).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        # Snapshot original TOD & UI state so we restore cleanly on exit
        prev_tod: dict[str, Any] | None = None
        try:
            tod_snap = await self._native.inspect(NativeSnapshot(action="get_time_of_day"))
            if isinstance(tod_snap.get("data"), dict):
                prev_tod = tod_snap["data"]
        except NativeMCPError:
            prev_tod = None

        frames: list[CapturedBookmarkFrame] = []
        sheet_items: list[tuple[str, Image.Image]] = []
        try:
            if request.hide_ui:
                await self._native.call(NativeUIVisibility(action="toggle_ui", show=False))

            for tod in request.tod_values:
                await self._native.call(
                    NativeTimeOfDay(action="set_time_of_day", time=tod, play=False)
                )
                for bm in request.bookmarks:
                    await self._native.call(self._pose_to_free_camera(bm))
                    if request.settle_ms > 0:
                        await asyncio.sleep(request.settle_ms / 1000.0)
                    _, img = await self._poll_native_screenshot(
                        scale=request.screenshot_scale, max_attempts=request.max_poll_attempts
                    )
                    tod_tag = f"{round(tod * 1000):04d}"
                    fname = f"{bm.id}_tod{tod_tag}.png"
                    fpath = out_dir / fname
                    buf = io.BytesIO()
                    img.save(buf, format="PNG")
                    png_bytes = buf.getvalue()
                    fpath.write_bytes(png_bytes)

                    cv = analyze_rgb_cv(img)
                    frames.append(
                        CapturedBookmarkFrame(
                            bookmark_id=bm.id,
                            tod=tod,
                            image_path=str(fpath),
                            sha256=hashlib.sha256(png_bytes).hexdigest(),
                            cv=cv,
                        )
                    )
                    flag_txt = "OK" if not cv.cv_flags else ",".join(cv.cv_flags)
                    lbl = f"{bm.id} | TOD={tod:.3f} | {flag_txt}"
                    sheet_items.append((lbl, img))
        finally:
            if request.hide_ui:
                try:
                    await self._native.call(NativeUIVisibility(action="toggle_ui", show=True))
                except NativeMCPError:
                    pass
            if prev_tod is not None and isinstance(prev_tod.get("time"), (int, float)):
                try:
                    await self._native.call(
                        NativeTimeOfDay(
                            action="set_time_of_day",
                            time=float(prev_tod["time"]),
                            play=bool(prev_tod.get("play", False)),
                        )
                    )
                except NativeMCPError:
                    pass

        sheet_path_str: str | None = None
        if request.build_contact_sheet and sheet_items:
            sheet_img = _build_contact_sheet(sheet_items, cols=2)
            sp = out_dir / "contact_sheet.png"
            sheet_img.save(sp, format="PNG")
            sheet_path_str = str(sp)

        flagged = sum(1 for f in frames if len(f.cv.cv_flags) > 0)
        return NativeCaptureBookmarksResult(
            capture_id=capture_id,
            output_dir=str(out_dir),
            contact_sheet_path=sheet_path_str,
            frames_captured=len(frames),
            flagged_frames_count=flagged,
            frames=frames,
        )

    async def visual_motion_audit(
        self, request: NativeVisualMotionAuditRequest
    ) -> NativeVisualMotionAuditResult:
        self._mods.ensure()
        audit_id = f"{request.mode}_{request.pose.id}_{uuid.uuid4().hex[:8]}"
        out_dir = (self._mods.artifacts / "captures" / audit_id).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        captured_imgs: list[Image.Image] = []
        try:
            if request.hide_ui:
                await self._native.call(NativeUIVisibility(action="toggle_ui", show=False))
            if request.tod is not None:
                await self._native.call(
                    NativeTimeOfDay(action="set_time_of_day", time=request.tod, play=False)
                )
            await self._native.call(self._pose_to_free_camera(request.pose))
            await asyncio.sleep(0.2)

            for i in range(request.frame_count):
                _, img = await self._poll_native_screenshot(
                    scale=request.screenshot_scale, max_attempts=request.max_poll_attempts
                )
                captured_imgs.append(img)
                if i + 1 < request.frame_count:
                    await asyncio.sleep(request.interval_ms / 1000.0)
        finally:
            if request.hide_ui:
                try:
                    await self._native.call(NativeUIVisibility(action="toggle_ui", show=True))
                except NativeMCPError:
                    pass

        # Convert frames to cropped luma arrays (downsampled <= 640px wide for speed)
        luma_frames: list[NDArray[np.float32]] = []
        roi = request.roi
        for img in captured_imgs:
            rgb = img.convert("RGB")
            if rgb.width > 640:
                rgb = rgb.resize(
                    (640, max(1, round(rgb.height * (640.0 / rgb.width)))),
                    Image.Resampling.BILINEAR,
                )
            w, h = rgb.size
            x0, x1 = int(w * roi.x0), max(int(w * roi.x0) + 8, int(w * roi.x1))
            y0, y1 = int(h * roi.y0), max(int(h * roi.y0) + 8, int(h * roi.y1))
            crop = np.asarray(rgb.crop((x0, y0, min(w, x1), min(h, y1))), dtype=np.float32)
            luma = 0.2126 * crop[:, :, 0] + 0.7152 * crop[:, :, 1] + 0.0722 * crop[:, :, 2]
            luma_frames.append(luma)

        # Save compact 4-frame visual evidence strip
        idxs = sorted(
            {0, len(captured_imgs) // 3, (2 * len(captured_imgs)) // 3, len(captured_imgs) - 1}
        )
        strip_items = [(f"frame {i + 1}/{len(captured_imgs)}", captured_imgs[i]) for i in idxs]
        strip_path = out_dir / f"{request.mode}_strip.png"
        _build_contact_sheet(strip_items, cols=min(4, len(strip_items)), thumb_w=360).save(
            strip_path, format="PNG"
        )

        if request.mode == "shimmer":
            hot_pct, mean_d = compute_shimmer_metrics(
                luma_frames, pixel_delta_threshold=request.pixel_delta_threshold
            )
            passed = hot_pct <= request.max_hot_pixel_pct
            verdict = "PASS_CALM" if passed else "FAIL_SHIMMER"
            return NativeVisualMotionAuditResult(
                passed=passed,
                mode="shimmer",
                verdict=verdict,
                audit_id=audit_id,
                output_dir=str(out_dir),
                strip_image_path=str(strip_path),
                frames_captured=len(captured_imgs),
                hot_pixel_pct=hot_pct,
                mean_temporal_delta=mean_d,
            )

        down_f, up_f, med_down, active_blocks = compute_vertical_flow_metrics(luma_frames)
        passed = active_blocks > 0 and down_f >= request.min_downward_fraction and med_down > 0.0
        verdict = (
            "PASS_DOWNHILL"
            if passed
            else (
                "FAIL_UPHILL_FLOW"
                if active_blocks > 0 and up_f > down_f
                else "FAIL_STAGNANT_OR_MIXED"
            )
        )
        return NativeVisualMotionAuditResult(
            passed=passed,
            mode="waterfall_flow",
            verdict=verdict,
            audit_id=audit_id,
            output_dir=str(out_dir),
            strip_image_path=str(strip_path),
            frames_captured=len(captured_imgs),
            downward_fraction=down_f,
            upward_fraction=up_f,
            median_down_px_per_frame=med_down,
            active_flow_blocks=active_blocks,
        )

    def visual_ab_compare(self, request: LevelVisualABCompareRequest) -> LevelVisualABCompareResult:
        self._mods.ensure()
        before_p = self._resolve_artifact_image(request.before)
        after_p = self._resolve_artifact_image(request.after)
        if not before_p.is_file() or not after_p.is_file():
            raise NotFoundError("Both before and after images must exist")

        im_b = Image.open(before_p).convert("RGB")
        im_a = Image.open(after_p).convert("RGB")
        if im_a.size != im_b.size:
            im_a = im_a.resize(im_b.size, Image.Resampling.BILINEAR)

        cv_b = analyze_rgb_cv(im_b)
        cv_a = analyze_rgb_cv(im_a)

        arr_b = np.asarray(im_b, dtype=np.float32)
        arr_a = np.asarray(im_a, dtype=np.float32)
        luma_b = 0.2126 * arr_b[:, :, 0] + 0.7152 * arr_b[:, :, 1] + 0.0722 * arr_b[:, :, 2]
        luma_a = 0.2126 * arr_a[:, :, 0] + 0.7152 * arr_a[:, :, 1] + 0.0722 * arr_a[:, :, 2]

        ssim = compute_global_ssim(luma_b, luma_a)
        abs_diff = np.abs(arr_a - arr_b)
        mean_abs = round(float(np.mean(abs_diff)), 3)
        p95_abs = round(float(np.percentile(abs_diff, 95)), 3)
        luma_delta = round(float(np.mean(luma_a) - np.mean(luma_b)), 3)

        review_id = f"{request.case_id}_{uuid.uuid4().hex[:8]}"
        out_dir = (self._mods.artifacts / "ab_reviews" / review_id).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        digest = hashlib.sha256(f"{request.seed}:{request.case_id}".encode()).digest()
        flip = (int.from_bytes(digest[:4], "big") % 2 == 1) if request.blind else False
        if flip:
            left_im, right_im = im_a, im_b
            left_lbl, right_lbl = "OPTION A", "OPTION B"
            mapping = {"A": "after", "B": "before"}
        else:
            left_im, right_im = im_b, im_a
            left_lbl = "OPTION A" if request.blind else "BEFORE (ORIGINAL)"
            right_lbl = "OPTION B" if request.blind else "AFTER (CANDIDATE)"
            mapping = {"A": "before", "B": "after"}

        diff_vis = np.clip(abs_diff * 3.5, 0.0, 255.0).astype(np.uint8)
        diff_im = Image.fromarray(diff_vis, mode="RGB")

        sbs = _build_contact_sheet(
            [(left_lbl, left_im), (right_lbl, right_im), ("DIFF x3.5", diff_im)],
            cols=3,
            thumb_w=480,
        )
        sbs_path = out_dir / "side_by_side_diff.png"
        sbs.save(sbs_path, format="PNG")

        html_path_str: str | None = None
        if request.build_html_wipe:
            left_png = out_dir / "option_a.png"
            right_png = out_dir / "option_b.png"
            left_im.save(left_png, format="PNG")
            right_im.save(right_png, format="PNG")
            html_p = out_dir / "ab_wipe_review.html"
            html_p.write_bytes(
                _render_html_wipe(
                    case_id=request.case_id,
                    left_rel="option_a.png",
                    right_rel="option_b.png",
                    left_label=left_lbl,
                    right_label=right_lbl,
                    blind=bool(request.blind),
                ).encode("utf-8")
            )
            html_path_str = str(html_p)

        key_path_str: str | None = None
        if request.blind:
            kp = out_dir / "sealed_ab_key.json"
            key_doc = {
                "created_at": utc_now_iso(),
                "seed": request.seed,
                "blind": True,
                "mapping": {request.case_id: mapping},
            }
            kp.write_bytes((json.dumps(key_doc, indent=2) + "\n").encode("utf-8"))
            key_path_str = str(kp)

        return LevelVisualABCompareResult(
            review_id=review_id,
            case_id=request.case_id,
            ssim=ssim,
            mean_abs_diff=mean_abs,
            p95_abs_diff=p95_abs,
            luma_delta=luma_delta,
            meets_ssim_threshold=(ssim >= request.min_ssim_threshold),
            blind=bool(request.blind),
            side_by_side_path=str(sbs_path),
            html_review_path=html_path_str,
            sealed_key_path=key_path_str,
            before_cv=cv_b,
            after_cv=cv_a,
        )
