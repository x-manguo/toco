"""Transparent 4-tier semantic `wait` presets + 0-Token visual settle convergence.

Presets (v5.2 locked spec):
  - `instant` : min 0.4s, no polling
  - `navigate`: min 1.0s, settle up to 2.0s (poll 0.4s)
  - `load`    : min 1.8s, settle up to 5.0s (poll 0.5s)
  - `launch`  : min 3.0s, settle up to 8.0s (poll 0.6s)
  - numeric `s`: pure sleep(s), clamped to remaining budget
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import time
from typing import Any, Callable

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WaitSpec:
    name: str
    min_s: float
    max_s: float
    poll_s: float
    settle_ratio_thresh: float = 0.05


WAIT_PRESETS: dict[str, WaitSpec] = {
    "instant": WaitSpec(name="instant", min_s=0.4, max_s=0.4, poll_s=0.0),
    "settle_short": WaitSpec(name="settle_short", min_s=0.45, max_s=1.1, poll_s=0.18, settle_ratio_thresh=0.025),
    "navigate": WaitSpec(name="navigate", min_s=1.0, max_s=2.0, poll_s=0.4),
    "load": WaitSpec(name="load", min_s=1.8, max_s=5.0, poll_s=0.5),
    "launch": WaitSpec(name="launch", min_s=3.0, max_s=8.0, poll_s=0.6),
}


def resolve_wait_spec(preset: str | int | float | None) -> WaitSpec:
    """Resolve a semantic preset name or explicit numeric seconds into a WaitSpec."""
    if preset is None:
        return WAIT_PRESETS["instant"]
    if isinstance(preset, (int, float)):
        sec = max(0.0, min(30.0, float(preset)))
        return WaitSpec(name=f"fixed:{sec:.2f}s", min_s=sec, max_s=sec, poll_s=0.0)
    key = str(preset).strip().lower()
    if key in WAIT_PRESETS:
        return WAIT_PRESETS[key]
    try:
        sec = max(0.0, min(30.0, float(key)))
        return WaitSpec(name=f"fixed:{sec:.2f}s", min_s=sec, max_s=sec, poll_s=0.0)
    except ValueError:
        logger.warning("Unknown wait preset %r; falling back to 'navigate'.", preset)
        return WAIT_PRESETS["navigate"]


def compute_masked_change(
    img_a: Image.Image,
    img_b: Image.Image,
    *,
    top_ratio: float = 0.12,
    bottom_ratio: float = 0.08,
    pixel_diff_thresh: float = 16.0,
) -> dict[str, float | bool]:
    """Compute fast 0-Token masked viewport change ratio + 8x8 dHash Hamming distance.

    Masks status bar (top 12%) and nav bar (bottom 8%) so clocks/battery/gesture pills
    never produce false movement signals.
    """
    thumb_w, thumb_h = 144, 320
    a_rgb = np.asarray(img_a.convert("RGB").resize((thumb_w, thumb_h), Image.Resampling.BILINEAR), dtype=np.float32)
    b_rgb = np.asarray(img_b.convert("RGB").resize((thumb_w, thumb_h), Image.Resampling.BILINEAR), dtype=np.float32)

    y0 = int(round(thumb_h * top_ratio))
    y1 = max(y0 + 10, int(round(thumb_h * (1.0 - bottom_ratio))))
    va_rgb, vb_rgb = a_rgb[y0:y1, :, :], b_rgb[y0:y1, :, :]

    # Max RGB channel delta catches dark-mode isoluminant highlights (e.g. #262626 -> #461d21)
    diff_max = np.max(np.abs(va_rgb - vb_rgb), axis=2)
    changed_mask = diff_max > pixel_diff_thresh
    changed_ratio = float(np.mean(changed_mask))
    mean_abs_diff = float(np.mean(diff_max))

    # Local 8x8 tile check catches focused chip/tab/toggle highlights without full-screen motion
    vh, vw = diff_max.shape
    max_tile_ratio = 0.0
    max_tile_mean = 0.0
    gy_edges = np.linspace(0, vh, 9, dtype=int)
    gx_edges = np.linspace(0, vw, 9, dtype=int)
    for r in range(8):
        ry0, ry1 = int(gy_edges[r]), int(gy_edges[r + 1])
        if ry1 <= ry0:
            continue
        for c in range(8):
            cx0, cx1 = int(gx_edges[c]), int(gx_edges[c + 1])
            if cx1 <= cx0:
                continue
            tr = float(np.mean(changed_mask[ry0:ry1, cx0:cx1]))
            tm = float(np.mean(diff_max[ry0:ry1, cx0:cx1]))
            if tr > max_tile_ratio:
                max_tile_ratio = tr
            if tm > max_tile_mean:
                max_tile_mean = tm
    local_changed = bool(max_tile_ratio >= 0.08 and max_tile_mean >= 4.0)

    # 8x8 structural dHash distance on masked viewport (tolerant to tiny blinking cursors/tickers)
    va_l = (0.299 * va_rgb[:, :, 0] + 0.587 * va_rgb[:, :, 1] + 0.114 * va_rgb[:, :, 2]).astype(np.uint8)
    vb_l = (0.299 * vb_rgb[:, :, 0] + 0.587 * vb_rgb[:, :, 1] + 0.114 * vb_rgb[:, :, 2]).astype(np.uint8)
    ha_arr = np.asarray(Image.fromarray(va_l).resize((9, 8), Image.Resampling.BILINEAR), dtype=np.int16)
    hb_arr = np.asarray(Image.fromarray(vb_l).resize((9, 8), Image.Resampling.BILINEAR), dtype=np.int16)
    bits_a = ha_arr[:, 1:] > ha_arr[:, :-1]
    bits_b = hb_arr[:, 1:] > hb_arr[:, :-1]
    dhash_dist = int(np.sum(bits_a != bits_b))

    return {
        "changed_ratio": round(changed_ratio, 4),
        "mean_abs_diff": round(mean_abs_diff, 3),
        "max_tile_changed_ratio": round(max_tile_ratio, 4),
        "dhash_dist": dhash_dist,
        "changed": bool(changed_ratio >= 0.015 or dhash_dist >= 3 or local_changed),
    }


def compute_swipe_change(
    img_a: Image.Image,
    img_b: Image.Image,
    *,
    pixel_diff_thresh: float = 16.0,
) -> dict[str, float | bool]:
    """Scroll-oriented change detector resistant to small blinking mascots/animations near bottom edge.

    Evaluates the standard masked viewport PLUS the central content band (`y in [0.15, 0.78]`)
    so tiny animations confined to the lower decorative footer of a static login/splash page
    do not falsely report `changed=True` on an unscrollable screen.
    """
    full = compute_masked_change(img_a, img_b, pixel_diff_thresh=pixel_diff_thresh)
    if not full["changed"]:
        return full
    # Large global or structural change is unmistakably real scrolling/navigation
    if float(full["changed_ratio"]) >= 0.035 or int(full["dhash_dist"]) >= 4:
        return full
    # For small borderline deltas, require actual change inside the central scrollable band [0.15..0.78]
    mid = compute_masked_change(
        img_a,
        img_b,
        top_ratio=0.15,
        bottom_ratio=0.22,
        pixel_diff_thresh=pixel_diff_thresh,
    )
    if not mid["changed"]:
        full["changed"] = False
        full["edge_only_animation"] = True
    return full


def compute_local_roi_drift(
    img_a: Image.Image,
    img_b: Image.Image,
    point_norm: tuple[float, float] | list[float],
    *,
    rx: float = 60.0,
    ry: float = 28.0,
    ncc_thresh: float = 0.65,
    jitter_ratio_thresh: float = 0.06,
    mean_delta_thresh: float = 12.0,
) -> dict[str, Any]:
    """Local pre-tap ROI stability guard around a normalized `[0..1000]` target point.

    Crops a tight button/icon-sized patch (`±60 x ±28` norm ≈ `58x60px` square on 486x1080)
    and flags drift ONLY when BOTH structural correlation drops (`ncc < 0.65`) AND
    non-trivial pixel change occurs (`p25_jit >= 0.06` or `mean_delta >= 12.0`):
      - Immune to video playback / toast fade / animations elsewhere on screen.
      - Immune to Material press-ripple brightness fade (`ncc ≈ 0.996`) and 1px UVC jitter.
      - Catches mid-flight list/page shifts (`>=12px`), skeleton->icon loads, and overlays.
    """
    nx = max(0.0, min(1000.0, float(point_norm[0])))
    ny = max(0.0, min(1000.0, float(point_norm[1])))

    def _crop(im: Image.Image) -> np.ndarray:
        w, h = im.size
        x0 = max(0, int(round((nx - rx) / 1000.0 * w)))
        x1 = min(w, int(round((nx + rx) / 1000.0 * w)))
        y0 = max(0, int(round((ny - ry) / 1000.0 * h)))
        y1 = min(h, int(round((ny + ry) / 1000.0 * h)))
        x1 = min(w, max(x0 + 4, x1))
        y1 = min(h, max(y0 + 4, y1))
        return np.asarray(im.convert("RGB").crop((x0, y0, x1, y1)), dtype=np.float32)

    pa = _crop(img_a)
    pb = _crop(img_b)
    if pa.shape != pb.shape:
        mh = min(pa.shape[0], pb.shape[0])
        mw = min(pa.shape[1], pb.shape[1])
        pa, pb = pa[:mh, :mw], pb[:mh, :mw]

    # 3x3 ±1px jitter-tolerant max-RGB delta (immune to sub-pixel UVC capture jitter)
    pad_b = np.pad(pb, ((1, 1), (1, 1), (0, 0)), mode="edge")
    ph, pw = pa.shape[0], pa.shape[1]
    min_d = np.full((ph, pw), 255.0, dtype=np.float32)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            cur = np.max(np.abs(pa - pad_b[1 + dy : 1 + dy + ph, 1 + dx : 1 + dx + pw, :]), axis=2)
            min_d = np.minimum(min_d, cur)
    p25_jit = float(np.mean(min_d > 25.0))

    # Grayscale normalized cross-correlation (immune to uniform press-ripple brightness changes)
    ga = 0.299 * pa[:, :, 0] + 0.587 * pa[:, :, 1] + 0.114 * pa[:, :, 2]
    gb = 0.299 * pb[:, :, 0] + 0.587 * pb[:, :, 1] + 0.114 * pb[:, :, 2]
    std_a = float(np.std(ga))
    std_b = float(np.std(gb))
    mean_delta = abs(float(ga.mean() - gb.mean()))
    if std_a < 5.0 and std_b < 5.0:
        ncc = 1.0 if mean_delta < mean_delta_thresh else 0.0
    elif std_a < 2.0 or std_b < 2.0:
        ncc = 0.0
    else:
        ga0 = ga - ga.mean()
        gb0 = gb - gb.mean()
        denom = float(np.sqrt(np.sum(ga0 ** 2) * np.sum(gb0 ** 2)))
        ncc = float(np.sum(ga0 * gb0) / (denom + 1e-8))

    drifted = bool(ncc < ncc_thresh and (p25_jit >= jitter_ratio_thresh or mean_delta >= mean_delta_thresh))
    return {
        "drifted": drifted,
        "ncc": round(ncc, 4),
        "p25_jit": round(p25_jit, 4),
        "mean_delta": round(mean_delta, 2),
    }


def wait_and_settle(
    preset: str | int | float | None,
    *,
    screenshot_fn: Callable[[], Image.Image] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.monotonic,
    deadline_mono: float | None = None,
) -> tuple[Image.Image | None, dict[str, Any]]:
    """Wait minimum preset duration, then optionally poll 0-Token frame diffs until settled."""
    spec = resolve_wait_spec(preset)
    t0 = now_fn()

    def _clamped_sleep(dur: float) -> float:
        if dur <= 0.0:
            return 0.0
        if deadline_mono is not None:
            rem = max(0.0, deadline_mono - now_fn())
            dur = min(dur, rem)
        if dur > 0.0:
            sleep_fn(dur)
        return dur

    _clamped_sleep(spec.min_s)

    if spec.poll_s <= 0.0 or spec.max_s <= spec.min_s or screenshot_fn is None:
        img = screenshot_fn() if screenshot_fn is not None else None
        return img, {
            "preset": spec.name,
            "settled": True,
            "polls": 0,
            "elapsed_s": round(now_fn() - t0, 3),
        }

    prev = screenshot_fn()
    polls = 0
    settled = False
    last_ratio = 1.0
    last_dhash = 64

    while True:
        elapsed = now_fn() - t0
        if elapsed >= spec.max_s:
            break
        if deadline_mono is not None and now_fn() >= deadline_mono:
            break
        step = min(spec.poll_s, max(0.05, spec.max_s - elapsed))
        if _clamped_sleep(step) <= 0.0:
            break
        curr = screenshot_fn()
        polls += 1
        chg = compute_masked_change(prev, curr)
        last_ratio = float(chg["changed_ratio"])
        last_dhash = int(chg["dhash_dist"])
        prev = curr
        if last_ratio < spec.settle_ratio_thresh and last_dhash <= 4:
            settled = True
            break

    return prev, {
        "preset": spec.name,
        "settled": settled,
        "polls": polls,
        "last_changed_ratio": last_ratio,
        "last_dhash_dist": last_dhash,
        "elapsed_s": round(now_fn() - t0, 3),
    }
