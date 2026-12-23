"""Zero-CV-dependency 8-band row-signature lossless long-screenshot stitcher & scroll-delta aligner.

Adapted from the 4-step 8-band pipeline (wayscrollshot / scrollshot / screenshot-splicing)
with empirical median sticky-chrome detection so Frame 0 transparent headers transitioning
to sticky opaque headers on Frames 1..N never break alignment.
"""
from __future__ import annotations

from pathlib import Path
import time
from typing import Any

import numpy as np
from PIL import Image


def extract_8band_signature(
    img: Image.Image,
    *,
    num_bands: int = 8,
    margin_ratio: float = 0.08,
) -> np.ndarray:
    """Compress a full-resolution portrait screenshot into an (H, 8) float32 grayscale row signature.

    Trims left/right 8% edges to avoid dynamic scrollbars and window shadows.
    """
    gray = np.asarray(img.convert("L"), dtype=np.float32)
    _, w = gray.shape
    x0 = int(w * margin_ratio)
    x1 = max(x0 + num_bands, int(w * (1.0 - margin_ratio)))
    bands = np.array_split(gray[:, x0:x1], num_bands, axis=1)
    return np.column_stack([b.mean(axis=1) for b in bands])


def detect_fixed_chrome(
    sigs: list[np.ndarray],
    *,
    diff_thresh: float = 2.5,
    mode: str = "median",
) -> tuple[int, int, list[int], list[int]]:
    """Detect fixed top header and bottom bar heights via cross-band median row differences.

    Using `mode="median"` (default) robustly locks onto sticky opaque headers even when
    Frame 0 -> Frame 1 transitions from a transparent overlay header to a white sticky bar.
    """
    tops: list[int] = []
    bottoms: list[int] = []
    for a, b in zip(sigs[:-1], sigs[1:]):
        ha, hb = a.shape[0], b.shape[0]
        max_c = int(min(ha, hb) * 0.35)
        if max_c <= 0:
            continue

        top_diff = np.median(np.abs(a[:max_c] - b[:max_c]), axis=1)
        bot_diff = np.median(np.abs(a[ha - max_c :] - b[hb - max_c :]), axis=1)
        if float(np.mean(top_diff)) < 0.5 and float(np.mean(bot_diff)) < 0.5:
            continue  # Skip identical duplicate frames

        top = 0
        while top < max_c and top_diff[top] <= diff_thresh:
            top += 1
        bottom = 0
        while bottom < max_c and bot_diff[max_c - 1 - bottom] <= diff_thresh:
            bottom += 1

        tops.append(top)
        bottoms.append(bottom)

    if not tops:
        return 0, 0, tops, bottoms
    if mode == "min":
        return int(np.min(tops)), int(np.min(bottoms)), tops, bottoms
    return int(np.median(tops)), int(np.median(bottoms)), tops, bottoms


def find_overlap_height(
    sig_a: np.ndarray,
    sig_b: np.ndarray,
    top: int,
    bottom: int,
    *,
    min_overlap_ratio: float = 0.15,
    mad_all_max: float = 4.0,
    mad_tex_max: float = 6.0,
) -> tuple[int, dict[str, Any]]:
    """Find vertical pixel overlap between two adjacent scrolling frames' active viewports.

    Returns `(overlap_px, meta)`:
      - `overlap_px == -2`: identical duplicate frame
      - `overlap_px == 0`: no reliable overlap found (fallback to direct concat without chrome)
      - `overlap_px > 0`: exact vertical pixel overlap in the active viewport
    """
    a = sig_a[top : sig_a.shape[0] - bottom]
    b = sig_b[top : sig_b.shape[0] - bottom]
    ha, hb = a.shape[0], b.shape[0]
    min_h = min(ha, hb)
    if min_h <= 20:
        return 0, {"status": "too_small"}

    # Detect & exclude static sidebar bands
    band_change = np.mean(np.abs(a[:min_h] - b[:min_h]), axis=0)
    if ha == hb and float(np.max(band_change)) < 0.5:
        return -2, {"status": "duplicate", "max_band_change": round(float(np.max(band_change)), 3)}
    active_bands = band_change > 1.0
    if np.any(active_bands):
        a, b = a[:, active_bands], b[:, active_bands]

    # Texture row filter prevents blank white regions from false-matching at 0 MAD
    grad_a = np.mean(np.abs(np.diff(a, axis=0, prepend=a[:1])), axis=1)
    spread_a = np.ptp(a, axis=1) if a.shape[1] > 1 else grad_a
    textured_a = (grad_a + 0.5 * spread_a) > 2.0

    min_overlap = max(60, int(min_h * min_overlap_ratio))
    best_overlap = 0
    best_score = float("inf")
    best_meta: dict[str, Any] = {"status": "no_overlap"}

    for overlap in range(min_h - 1, min_overlap - 1, -1):
        sub_a = a[ha - overlap :]
        sub_b = b[:overlap]
        tex_mask = textured_a[ha - overlap :]
        tex_count = int(np.sum(tex_mask))
        if tex_count < min(15, max(4, overlap // 20)):
            continue

        # Robust across-band median: completely immune to floating PIP live-stream windows
        # or corner badges occupying up to ~3 of the 8 vertical bands.
        diff_rows = np.median(np.abs(sub_a - sub_b), axis=1)
        # Fast median pre-filter before trimmed-mean calculation
        if float(np.median(diff_rows)) > mad_all_max:
            continue

        # 85% trimmed mean across rows: ignores thin floating dynamic banners/tickers
        # (e.g. "2.3万人在抢优惠") that only cover a small fraction of the overlap height.
        k_all = max(1, int(len(diff_rows) * 0.85))
        mad_all = float(np.mean(np.partition(diff_rows, k_all - 1)[:k_all]))
        if mad_all > mad_all_max:
            continue

        tex_diffs = diff_rows[tex_mask]
        k_tex = max(1, int(len(tex_diffs) * 0.85))
        mad_tex = float(np.mean(np.partition(tex_diffs, k_tex - 1)[:k_tex]))
        if mad_tex > mad_tex_max:
            continue

        score = mad_all + 0.5 * mad_tex - 0.05 * (overlap / min_h)
        if score < best_score:
            best_score = score
            best_overlap = overlap
            best_meta = {
                "status": "matched",
                "mad_all": round(mad_all, 3),
                "mad_tex": round(mad_tex, 3),
                "tex_count": tex_count,
                "score": round(score, 4),
            }

    return best_overlap, best_meta


def _apply_header_transition_fallback(
    sigs: list[np.ndarray],
    heights: list[int],
    top: int,
    bottom: int,
    *,
    min_overlap_ratio: float,
) -> tuple[int, int]:
    """Fallback when Frame 0 transparent overlay turns into an opaque sticky bar on Frame 1."""
    if top == 0 and len(sigs) >= 2:
        ov0, _ = find_overlap_height(sigs[0], sigs[1], 0, bottom, min_overlap_ratio=min_overlap_ratio)
        if ov0 == 0:
            fb_top = int(round(min(heights[0], heights[1]) * 0.14))
            fb_bot = max(bottom, int(round(min(heights[0], heights[1]) * 0.05)))
            ov_fb, _ = find_overlap_height(sigs[0], sigs[1], fb_top, fb_bot, min_overlap_ratio=min_overlap_ratio)
            if ov_fb > 0:
                return fb_top, fb_bot
    return top, bottom


def _find_overlap_with_dynamic_chrome_fallback(
    sig_a: np.ndarray,
    sig_b: np.ndarray,
    top: int,
    bottom: int,
    *,
    min_overlap_ratio: float,
) -> tuple[int, dict[str, Any], int, int]:
    """Run standard overlap matching, retrying once with temporary wide top/bottom chrome crop
    when `no_overlap` occurs (handles browsers like Chrome hiding translate/address bars mid-scroll).
    """
    ov, meta = find_overlap_height(sig_a, sig_b, top, bottom, min_overlap_ratio=min_overlap_ratio)
    if ov != 0:
        return ov, meta, top, bottom
    min_h = min(len(sig_a), len(sig_b))
    fb_top = max(top, int(round(min_h * 0.18)))
    fb_bot = max(bottom, int(round(min_h * 0.18)))
    if fb_top == top and fb_bot == bottom:
        return ov, meta, top, bottom
    ov_fb, meta_fb = find_overlap_height(sig_a, sig_b, fb_top, fb_bot, min_overlap_ratio=min_overlap_ratio)
    if ov_fb > 0 or ov_fb == -2:
        meta_fb = dict(meta_fb)
        meta_fb["dynamic_chrome_fallback"] = True
        return ov_fb, meta_fb, fb_top, fb_bot
    return ov, meta, top, bottom


def compute_scroll_deltas(
    images: list[Image.Image | str | Path],
    *,
    chrome_mode: str = "median",
    min_overlap_ratio: float = 0.12,
) -> dict[str, Any]:
    """Compute fixed chrome heights, adjacent overlaps, and cumulative scroll offsets (`cum_dy_px`)."""
    t0 = time.perf_counter()
    sigs: list[np.ndarray] = []
    heights: list[int] = []
    width: int | None = None
    for item in images:
        if isinstance(item, Image.Image):
            im = item
            close_it = False
        else:
            im = Image.open(item)
            close_it = True
        try:
            w, h = im.size
            if width is None:
                width = w
            elif w != width:
                raise ValueError(f"Inconsistent image width: {w} != {width}")
            heights.append(h)
            sigs.append(extract_8band_signature(im))
        finally:
            if close_it:
                im.close()

    if len(sigs) < 2:
        h0 = heights[0] if heights else 0
        return {
            "width": width or 0,
            "heights": heights,
            "top_px": 0,
            "bottom_px": 0,
            "overlaps": [],
            "cum_dy_px": [0] if heights else [],
            "sigs": sigs,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    top_px, bot_px, per_tops, per_bots = detect_fixed_chrome(sigs, mode=chrome_mode)
    top_px, bot_px = _apply_header_transition_fallback(
        sigs, heights, top_px, bot_px, min_overlap_ratio=min_overlap_ratio
    )
    overlaps: list[int] = []
    cum_dy: list[int] = [0]
    pair_meta: list[dict[str, Any]] = []
    for i in range(1, len(sigs)):
        ov, meta, p_top, p_bot = _find_overlap_with_dynamic_chrome_fallback(
            sigs[i - 1], sigs[i], top_px, bot_px, min_overlap_ratio=min_overlap_ratio
        )
        overlaps.append(ov)
        pair_meta.append(meta)
        viewport_h = max(1, heights[i] - p_top - p_bot)
        if ov == -2:
            dy = 0
        elif ov > 0:
            dy = max(0, viewport_h - ov)
        else:
            dy = viewport_h
        cum_dy.append(cum_dy[-1] + dy)

    return {
        "width": width or 0,
        "heights": heights,
        "top_px": top_px,
        "bottom_px": bot_px,
        "per_pair_tops": per_tops,
        "per_pair_bottoms": per_bots,
        "overlaps": overlaps,
        "cum_dy_px": cum_dy,
        "pair_meta": pair_meta,
        "sigs": sigs,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def stitch_screenshots(
    image_paths: list[Image.Image | str | Path],
    output_path: str | Path | None = None,
    *,
    chrome_mode: str = "median",
    min_overlap_ratio: float = 0.15,
) -> tuple[Image.Image, dict[str, Any]]:
    """Stitch a sequence of same-width vertical screenshots (paths or PIL Images) into one lossless long PNG.

    Returns `(stitched_image, diagnostics)`. Never resamples pixels (pure row slicing).
    Includes a 2-frame transparent-to-sticky header fallback when `top == 0` yields zero overlap.
    """
    if not image_paths:
        raise ValueError("stitch_screenshots requires at least 1 image")

    t0 = time.perf_counter()
    loaded_sources: list[Image.Image | Path] = []
    sigs: list[np.ndarray] = []
    heights: list[int] = []
    width: int | None = None
    for item in image_paths:
        if isinstance(item, Image.Image):
            im = item.convert("RGB")
            w, h = im.size
            if width is None:
                width = w
            elif w != width:
                raise ValueError(f"Image width mismatch: {w} != {width}")
            heights.append(h)
            sigs.append(extract_8band_signature(im))
            loaded_sources.append(im)
        else:
            p = Path(item)
            with Image.open(p) as im:
                w, h = im.size
                if width is None:
                    width = w
                elif w != width:
                    raise ValueError(f"Image width mismatch: {p} ({w} != {width})")
                heights.append(h)
                sigs.append(extract_8band_signature(im))
            loaded_sources.append(p)

    def _open_rgb(src: Image.Image | Path) -> Image.Image:
        return src.copy() if isinstance(src, Image.Image) else Image.open(src).convert("RGB")

    if len(loaded_sources) == 1:
        single = _open_rgb(loaded_sources[0])
        if output_path is not None:
            Path(output_path).parent.mkdir(parents=True, exist_ok=True)
            single.save(output_path)
        return single, {
            "input_frames": 1,
            "valid_frames": 1,
            "skipped_dups": [],
            "top_px": 0,
            "bottom_px": 0,
            "overlaps": [],
            "zero_overlap_count": 0,
            "total_height_px": heights[0],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    top, bottom, per_tops, per_bots = detect_fixed_chrome(sigs, mode=chrome_mode)
    top, bottom = _apply_header_transition_fallback(
        sigs, heights, top, bottom, min_overlap_ratio=min_overlap_ratio
    )

    valid_idx = [0]
    overlaps: list[int] = []
    pair_tops: list[int] = []
    pair_bots: list[int] = []
    skipped_dups: list[int] = []
    for i in range(1, len(sigs)):
        ov, _, p_top, p_bot = _find_overlap_with_dynamic_chrome_fallback(
            sigs[valid_idx[-1]], sigs[i], top, bottom, min_overlap_ratio=min_overlap_ratio
        )
        if ov == -2:
            skipped_dups.append(i)
            continue
        valid_idx.append(i)
        overlaps.append(max(0, ov))
        pair_tops.append(p_top)
        pair_bots.append(p_bot)

    if len(valid_idx) == 1:
        single = _open_rgb(loaded_sources[0])
        if output_path is not None:
            Path(output_path).parent.mkdir(parents=True, exist_ok=True)
            single.save(output_path)
        return single, {
            "input_frames": len(loaded_sources),
            "valid_frames": 1,
            "skipped_dups": skipped_dups,
            "top_px": top,
            "bottom_px": bottom,
            "overlaps": [],
            "zero_overlap_count": 0,
            "total_height_px": heights[0],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    # Mid-overlap flattest line-spacing seam selection (avoids sticky header drop-shadow bands)
    seams: list[int] = []
    for k, ov in enumerate(overlaps):
        if ov <= 0:
            seams.append(0)
            continue
        idx_a, idx_b = valid_idx[k], valid_idx[k + 1]
        p_top, p_bot = pair_tops[k], pair_bots[k]
        ha = heights[idx_a] - p_top - p_bot
        hb = heights[idx_b] - p_top - p_bot
        radius = min(20, max(0, (min(ha, hb) - ov) // 2))
        mid = ov // 2
        lo, hi = max(0, mid - radius), min(ov, mid + radius + 1)
        win_a = sigs[idx_a][p_top + ha - ov + lo : p_top + ha - ov + hi]
        win_b = sigs[idx_b][p_top + lo : p_top + hi]
        row_err = np.median(np.abs(win_a - win_b), axis=1)
        flatness = np.median(np.abs(np.diff(win_b, axis=0, prepend=win_b[:1])), axis=1)
        seams.append(lo + int(np.argmin(row_err * 2.0 + flatness * 0.2)))

    slices: list[tuple[Image.Image | Path, int, int]] = []
    seam_ys: list[int] = []
    y_acc = 0
    for k, idx in enumerate(valid_idx):
        y0 = 0 if k == 0 else (pair_tops[k - 1] + seams[k - 1])
        y1 = (
            heights[idx]
            if k == len(valid_idx) - 1
            else (heights[idx] - pair_bots[k] - (overlaps[k] - seams[k]))
        )
        if y1 > y0:
            slices.append((loaded_sources[idx], y0, y1))
            if k > 0:
                seam_ys.append(y_acc)
            y_acc += y1 - y0

    assert width is not None
    total_h = sum(y1 - y0 for _, y0, y1 in slices)
    canvas = Image.new("RGB", (width, total_h))
    y_cursor = 0
    for src, y0, y1 in slices:
        if isinstance(src, Image.Image):
            canvas.paste(src.crop((0, y0, width, y1)), (0, y_cursor))
        else:
            with Image.open(src) as im:
                canvas.paste(im.convert("RGB").crop((0, y0, width, y1)), (0, y_cursor))
        y_cursor += y1 - y0

    if output_path is not None:
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        canvas.save(output_path)

    return canvas, {
        "input_frames": len(loaded_sources),
        "valid_frames": len(valid_idx),
        "skipped_dups": skipped_dups,
        "top_px": top,
        "bottom_px": bottom,
        "per_pair_tops": per_tops,
        "per_pair_bottoms": per_bots,
        "overlaps": overlaps,
        "zero_overlap_count": sum(1 for o in overlaps if o == 0),
        "seam_ys": seam_ys,
        "total_height_px": total_h,
        "compression_ratio": round(total_h / max(1, sum(heights)), 3),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }
