"""Production localization engine: Decision visual locator (`d1_expand_v2_guarded`), local OCR, and LocatorRegistry.

Faithful port of the empirically validated `d1_expand_v2_guarded` pipeline:
- Stage 1: full-screen 1-based 5x11 ortho (`vis1 >= 0.25`, `none_cutoff=0.50`, anti-split-vote + soft centroid)
- Stage 2: outward-expanded 350x350 ROI paired 2-image (`1080x640` wide strip + `630x630` 4-palette adaptive 7x7 ortho)
- Guard: self-consistency contradiction fallback (`s1_vis >= 0.65` and `s2_pt is None`) -> 2D `zoom_3stage`

Local zero-cost OCR (`OcrLocatorBackend`) routes `kind="ocr"` through `toco.tools.ocr_engine` and
transparently falls back to `vision` whenever the caller also supplies visual fallback descriptors.
"""
from __future__ import annotations

import base64
import colorsys
from dataclasses import dataclass, field
import io
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Protocol

from PIL import Image, ImageDraw, ImageFont

from toco.core.coords import norm_to_pixel, pixel_to_norm
from toco.core.types import Locator, NotImplementedStrategyError, TocoValidationError
from toco.models.gateway import DECISION_INPUT_PRICE_PER_MILLION, DecisionClient
from toco.storage.media import MediaStore
from toco.tools.recorder import RunRecorder

STAGE1_VIS_THRESHOLD = 0.25
CONTRADICTION_S1_VIS_MIN = 0.65
REFERENCE_SHORT_EDGE = 1080.0


def resolution_scale(size: tuple[int, int]) -> float:
    """Uniform scale factor relative to a 1080px short-edge reference display."""
    return max(0.25, float(min(size[0], size[1])) / REFERENCE_SHORT_EDGE)


def adaptive_micro_crop_size(size: tuple[int, int], *, base_1080: int = 350) -> int:
    """Compute Stage-2 micro crop edge (px) keeping a constant ~32.4% short-edge FOV across resolutions."""
    w, h = size
    scaled = int(round(base_1080 * resolution_scale(size)))
    return max(96, min(w, h, scaled))


def adaptive_wide_strip_height(size: tuple[int, int], *, base_1080: int = 640) -> int:
    """Compute Stage-2 wide strip height (px) keeping a constant ~59.3% short-edge FOV across resolutions."""
    _, h = size
    scaled = int(round(base_1080 * resolution_scale(size)))
    return max(160, min(h, scaled))

ADAPTIVE_PALETTES: dict[str, dict[str, Any]] = {
    "dark_default": {
        "name": "dark_default",
        "v_line": (34, 211, 238, 235),
        "h_line": (250, 190, 40, 235),
        "halo": (0, 0, 0, 165),
        "badge_bg": (15, 23, 42, 225),
        "badge_fg": (253, 224, 71, 255),
        "badge_border": (34, 211, 238, 235),
        "margin_bg": (20, 22, 28),
        "margin_col_fg": (125, 211, 252),
        "margin_row_fg": (253, 224, 71),
    },
    "light_surface": {
        "name": "light_surface",
        "v_line": (29, 78, 216, 235),
        "h_line": (219, 39, 119, 235),
        "halo": (255, 255, 255, 190),
        "badge_bg": (15, 23, 42, 225),
        "badge_fg": (255, 255, 255, 255),
        "badge_border": (219, 39, 119, 240),
        "margin_bg": (22, 24, 32),
        "margin_col_fg": (147, 197, 253),
        "margin_row_fg": (249, 168, 212),
    },
    "warm_bg_cool_grid": {
        "name": "warm_bg_cool_grid",
        "v_line": (16, 185, 129, 245),
        "h_line": (37, 99, 235, 245),
        "halo": (255, 255, 255, 200),
        "badge_bg": (6, 40, 32, 230),
        "badge_fg": (110, 231, 183, 255),
        "badge_border": (16, 185, 129, 245),
        "margin_bg": (18, 24, 28),
        "margin_col_fg": (110, 231, 183),
        "margin_row_fg": (147, 197, 253),
    },
    "cool_bg_warm_grid": {
        "name": "cool_bg_warm_grid",
        "v_line": (249, 115, 22, 245),
        "h_line": (236, 72, 153, 245),
        "halo": (15, 15, 20, 195),
        "badge_bg": (30, 14, 10, 230),
        "badge_fg": (253, 224, 71, 255),
        "badge_border": (249, 115, 22, 245),
        "margin_bg": (24, 20, 24),
        "margin_col_fg": (253, 186, 116),
        "margin_row_fg": (249, 168, 212),
    },
}


# ---------------------------------------------------------------------------
# Geometry & Overlay Renderers
# ---------------------------------------------------------------------------


def _grid_font(size: int) -> ImageFont.ImageFont:
    for p in (
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        if Path(p).exists():
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def _zh_font(size: int) -> ImageFont.ImageFont:
    for p in (
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    ):
        if Path(p).exists():
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def png_bytes(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def img_part(image: Image.Image, resolution: str = "medium") -> dict[str, Any]:
    return {
        "type": "image",
        "data": base64.b64encode(png_bytes(image)).decode("ascii"),
        "mime_type": "image/png",
        "resolution": resolution,
    }


def box_center(box: list[int]) -> list[int]:
    return [(box[0] + box[2]) // 2, (box[1] + box[3]) // 2]


def grid_cells(size: tuple[int, int], columns: int = 5, rows: int = 11) -> list[dict[str, Any]]:
    w, h = size
    xs = [round(i * w / columns) for i in range(columns + 1)]
    ys = [round(i * h / rows) for i in range(rows + 1)]
    return [
        {
            "id": f"r{r + 1:02d}c{c + 1:02d}",
            "row": r + 1,
            "column": c + 1,
            "bounds": [xs[c], ys[r], xs[c + 1], ys[r + 1]],
        }
        for r in range(rows)
        for c in range(columns)
    ]


def draw_grid(
    image: Image.Image,
    columns: int = 5,
    rows: int = 11,
) -> tuple[Image.Image, list[dict[str, Any]], dict[str, Any]]:
    w, h = image.size
    s = resolution_scale((w, h))
    margin = max(22, min(48, int(round(42 * s))))
    font_size = max(14, min(28, int(round(24 * s))))
    line_w = max(1, int(round(2 * max(0.6, s))))
    canvas = Image.new("RGB", (w + 2 * margin, h + 2 * margin), (22, 22, 22))
    canvas.paste(image, (margin, margin))
    draw = ImageDraw.Draw(canvas)
    face = _grid_font(font_size)
    cells = grid_cells(image.size, columns, rows)
    xs = [round(i * w / columns) for i in range(columns + 1)]
    ys = [round(i * h / rows) for i in range(rows + 1)]
    for x in xs:
        draw.line((margin + x, margin, margin + x, margin + h), fill=(25, 185, 235), width=line_w)
    for y in ys:
        draw.line((margin, margin + y, margin + w, margin + y), fill=(250, 160, 30), width=line_w)
    for c in range(columns):
        cx = margin + (xs[c] + xs[c + 1]) / 2
        for y in (margin / 2, margin + h + margin / 2):
            draw.text((cx, y), str(c + 1), font=face, fill="white", anchor="mm")
    for r in range(rows):
        cy = margin + (ys[r] + ys[r + 1]) / 2
        for x in (margin / 2, margin + w + margin / 2):
            draw.text((x, cy), str(r + 1), font=face, fill="white", anchor="mm")
    return canvas, cells, {"content_offset": [margin, margin], "source_size": [w, h]}


def expanded_crop(box: list[int], size: tuple[int, int], padding: float = 0.2) -> list[int]:
    w, h = size
    bw, bh = box[2] - box[0], box[3] - box[1]
    return [
        max(0, round(box[0] - bw * padding)),
        max(0, round(box[1] - bh * padding)),
        min(w, round(box[2] + bw * padding)),
        min(h, round(box[3] + bh * padding)),
    ]


def map_local_point(point: list[int], crop: list[int]) -> list[int]:
    return [point[0] + crop[0], point[1] + crop[1]]


def compute_micro_box(
    image_size: tuple[int, int],
    seed_point: list[int],
    crop_size: int | None = None,
) -> list[int]:
    w, h = image_size
    eff_crop = adaptive_micro_crop_size(image_size) if crop_size is None else int(crop_size)
    cw = min(eff_crop, w)
    ch = min(eff_crop, h)
    sx, sy = int(round(seed_point[0])), int(round(seed_point[1]))
    x0 = max(0, min(w - cw, sx - cw // 2))
    y0 = max(0, min(h - ch, sy - ch // 2))
    return [x0, y0, x0 + cw, y0 + ch]


def compute_wide_strip_box(
    image_size: tuple[int, int],
    micro_box: list[int],
    strip_height: int | None = None,
) -> list[int]:
    w, h = image_size
    mh = micro_box[3] - micro_box[1]
    eff_strip = adaptive_wide_strip_height(image_size) if strip_height is None else int(strip_height)
    sh = min(h, max(eff_strip, mh))
    cy = (micro_box[1] + micro_box[3]) // 2
    y0 = max(0, min(h - sh, cy - sh // 2))
    if micro_box[1] < y0:
        y0 = micro_box[1]
    if micro_box[3] > y0 + sh:
        y0 = max(0, micro_box[3] - sh)
    return [0, y0, w, min(h, y0 + sh)]


def render_wide_strip_with_roi(
    image: Image.Image,
    micro_box: list[int],
    strip_height: int | None = None,
) -> tuple[Image.Image, list[int]]:
    strip_box = compute_wide_strip_box(image.size, micro_box, strip_height=strip_height)
    strip = image.crop(tuple(strip_box)).convert("RGBA")
    local_roi = [
        micro_box[0] - strip_box[0],
        micro_box[1] - strip_box[1],
        micro_box[2] - strip_box[0],
        micro_box[3] - strip_box[1],
    ]
    s = resolution_scale(image.size)
    outer_w = max(2, int(round(6 * s)))
    inner_off = max(2, int(round(5 * s)))
    inner_w = max(1, int(round(2 * s)))
    ov = Image.new("RGBA", strip.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    d.rectangle(tuple(local_roi), fill=(239, 68, 68, 22), outline=(239, 68, 68, 255), width=outer_w)
    inner = [
        local_roi[0] + inner_off,
        local_roi[1] + inner_off,
        local_roi[2] - inner_off,
        local_roi[3] - inner_off,
    ]
    if inner[2] > inner[0] and inner[3] > inner[1]:
        d.rectangle(tuple(inner), outline=(255, 255, 255, 220), width=inner_w)
    return Image.alpha_composite(strip, ov).convert("RGB"), strip_box


def overview_with_roi(image: Image.Image, roi_box: list[int]) -> Image.Image:
    rgba = image.convert("RGBA")
    s = resolution_scale(image.size)
    outer_w = max(3, int(round(8 * s)))
    inner_off = max(2, int(round(6 * s)))
    inner_w = max(1, int(round(2 * s)))
    ov = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    d.rectangle(tuple(roi_box), fill=(239, 68, 68, 24), outline=(239, 68, 68, 255), width=outer_w)
    inner = [
        roi_box[0] + inner_off,
        roi_box[1] + inner_off,
        roi_box[2] - inner_off,
        roi_box[3] - inner_off,
    ]
    if inner[2] > inner[0] and inner[3] > inner[1]:
        d.rectangle(tuple(inner), outline=(255, 255, 255, 210), width=inner_w)
    return Image.alpha_composite(rgba, ov).convert("RGB")


def zoom_viewport_step(
    viewport: list[int],
    columns: int,
    rows: int,
    cell_id: str,
    pad_ratio: float,
    image_size: tuple[int, int],
) -> list[int]:
    vw = max(1, viewport[2] - viewport[0])
    vh = max(1, viewport[3] - viewport[1])
    cells = grid_cells((vw, vh), columns, rows)
    sel = next(c for c in cells if c["id"] == cell_id)
    lb = sel["bounds"]
    abs_box = [viewport[0] + lb[0], viewport[1] + lb[1], viewport[0] + lb[2], viewport[1] + lb[3]]
    return expanded_crop(abs_box, image_size, pad_ratio)


def pick_adaptive_grid_palette(crop: Image.Image) -> dict[str, Any]:
    small = crop.convert("RGB").resize((48, 48), Image.Resampling.BILINEAR)
    pixels = list(small.get_flattened_data() if hasattr(small, "get_flattened_data") else small.getdata())
    n = max(1, len(pixels))
    luma_sum = 0.0
    warm_cnt = 0
    cool_cnt = 0
    for r, g, b in pixels:
        luma_sum += 0.299 * r + 0.587 * g + 0.114 * b
        h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
        if s >= 0.30 and v >= 0.25:
            deg = h * 360.0
            if deg <= 68.0 or deg >= 335.0:
                warm_cnt += 1
            elif 165.0 <= deg <= 258.0:
                cool_cnt += 1

    avg_luma = luma_sum / n
    warm_ratio = warm_cnt / n
    cool_ratio = cool_cnt / n

    if warm_ratio >= 0.22 and warm_ratio >= cool_ratio:
        chosen = dict(ADAPTIVE_PALETTES["warm_bg_cool_grid"])
    elif cool_ratio >= 0.22:
        chosen = dict(ADAPTIVE_PALETTES["cool_bg_warm_grid"])
    elif avg_luma >= 155.0:
        chosen = dict(ADAPTIVE_PALETTES["light_surface"])
    else:
        chosen = dict(ADAPTIVE_PALETTES["dark_default"])

    chosen["stats"] = {
        "avg_luma": round(avg_luma, 1),
        "warm_ratio": round(warm_ratio, 3),
        "cool_ratio": round(cool_ratio, 3),
    }
    return chosen


def render_adaptive_grid(
    image: Image.Image,
    box: list[int],
    cols: int,
    rows: int,
    *,
    target_size: int = 630,
    numbered_cells: bool = False,
) -> tuple[Image.Image, dict[str, Any]]:
    crop_raw = image.crop(tuple(box))
    pal = pick_adaptive_grid_palette(crop_raw)
    crop = crop_raw.resize((target_size, target_size), Image.Resampling.LANCZOS).convert("RGBA")
    ov = Image.new("RGBA", (target_size, target_size), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)

    xs = [round(i * target_size / cols) for i in range(cols + 1)]
    ys = [round(i * target_size / rows) for i in range(rows + 1)]

    for x in xs[1:-1]:
        d.line((x, 0, x, target_size), fill=pal["halo"], width=4)
        d.line((x, 0, x, target_size), fill=pal["v_line"], width=2)
    for y in ys[1:-1]:
        d.line((0, y, target_size, y), fill=pal["halo"], width=4)
        d.line((0, y, target_size, y), fill=pal["h_line"], width=2)

    if numbered_cells:
        f_num = _zh_font(22 if cols <= 3 else 18)
        bs = 28 if cols <= 3 else 24
        for r in range(rows):
            for c in range(cols):
                idx = r * cols + c + 1
                bx, by = xs[c] + 6, ys[r] + 6
                d.rounded_rectangle(
                    (bx, by, bx + bs, by + bs),
                    radius=6,
                    fill=pal["badge_bg"],
                    outline=pal["badge_border"],
                    width=2,
                )
                d.text((bx + bs / 2, by + bs / 2), str(idx), font=f_num, fill=pal["badge_fg"], anchor="mm")
        comp = Image.alpha_composite(crop, ov).convert("RGB")
        pad = 10
        canvas = Image.new("RGB", (target_size + 2 * pad, target_size + 2 * pad), pal["margin_bg"])
        canvas.paste(comp, (pad, pad))
        ImageDraw.Draw(canvas).rectangle(
            (pad, pad, pad + target_size, pad + target_size),
            outline=pal["badge_border"][:3],
            width=2,
        )
        return canvas, pal

    comp = Image.alpha_composite(crop, ov).convert("RGB")
    margin = 44
    canvas = Image.new("RGB", (target_size + 2 * margin, target_size + 2 * margin), pal["margin_bg"])
    canvas.paste(comp, (margin, margin))
    cd = ImageDraw.Draw(canvas)
    cd.rectangle((margin, margin, margin + target_size, margin + target_size), outline=(140, 155, 175), width=2)
    f_lbl = _zh_font(22)
    for c in range(cols):
        cx = margin + (xs[c] + xs[c + 1]) / 2
        cd.text((cx, margin / 2), str(c + 1), font=f_lbl, fill=pal["margin_col_fg"], anchor="mm")
        cd.text((cx, margin + target_size + margin / 2), str(c + 1), font=f_lbl, fill=pal["margin_col_fg"], anchor="mm")
    for r in range(rows):
        cy = margin + (ys[r] + ys[r + 1]) / 2
        cd.text((margin / 2, cy), str(r + 1), font=f_lbl, fill=pal["margin_row_fg"], anchor="mm")
        cd.text((margin + target_size + margin / 2, cy), str(r + 1), font=f_lbl, fill=pal["margin_row_fg"], anchor="mm")
    return canvas, pal


def render_crosshair_preview(
    image: Image.Image,
    point_px: list[int],
    *,
    crop_size: int | None = None,
    min_output_edge: int = 360,
) -> Image.Image:
    """Render a crisp forensic crosshair crop centered around point_px (resolution-adaptive)."""
    eff_crop = adaptive_micro_crop_size(image.size, base_1080=360) if crop_size is None else int(crop_size)
    box = compute_micro_box(image.size, point_px, crop_size=eff_crop)
    raw_crop = image.crop(tuple(box)).convert("RGB")
    bw, bh = raw_crop.size
    longest = max(bw, bh, 1)
    if longest < min_output_edge:
        up_scale = float(min_output_edge) / float(longest)
        crop = raw_crop.resize(
            (max(1, int(round(bw * up_scale))), max(1, int(round(bh * up_scale)))),
            Image.Resampling.LANCZOS,
        )
    else:
        up_scale = 1.0
        crop = raw_crop
    d = ImageDraw.Draw(crop)
    lx = int(round((point_px[0] - box[0]) * up_scale))
    ly = int(round((point_px[1] - box[1]) * up_scale))
    arm = 24
    gap = 9
    # Hollow crosshair arms so small glyphs at exact center stay readable
    d.line((lx - arm, ly, lx - gap, ly), fill=(239, 68, 68), width=3)
    d.line((lx + gap, ly, lx + arm, ly), fill=(239, 68, 68), width=3)
    d.line((lx, ly - arm, lx, ly - gap), fill=(239, 68, 68), width=3)
    d.line((lx, ly + gap, lx, ly + arm), fill=(239, 68, 68), width=3)
    d.ellipse((lx - 8, ly - 8, lx + 8, ly + 8), outline=(239, 68, 68), width=2)
    d.ellipse((lx - 2, ly - 2, lx + 2, ly + 2), fill=(250, 204, 21), outline=(0, 0, 0), width=1)
    return crop


# ---------------------------------------------------------------------------
# Soft Probability Decoders & Guard Logic
# ---------------------------------------------------------------------------


def parse_axis_soft_index(
    ans_entry: dict[str, Any] | None,
    prefix: str,
    n_bins: int,
    *,
    none_cutoff: float = 0.50,
    neighbor_min_p: float = 0.25,
    neighbor_rel_ratio: float = 0.45,
) -> tuple[float | None, int | None, float | None, float]:
    """Anti-split-vote 1D axis decoder with local ±1 neighbor soft centroid."""
    if not ans_entry:
        return None, None, None, 1.0
    probs = ans_entry.get("probabilities") or {}
    p_none = float(probs.get("none", 0.0))
    if probs:
        valid = {i: float(probs.get(f"{prefix}{i}", 0.0)) for i in range(1, n_bins + 1)}
        if p_none >= none_cutoff or sum(valid.values()) <= 0.0:
            return None, None, None, p_none
        best_i = max(valid, key=lambda k: valid[k])
        best_p = valid[best_i]
        num = 0.0
        den = 0.0
        for nb in (best_i - 1, best_i, best_i + 1):
            if 1 <= nb <= n_bins:
                pv = valid[nb]
                if nb == best_i or (pv >= neighbor_min_p and pv >= best_p * neighbor_rel_ratio):
                    num += pv * ((nb - 0.5) / n_bins)
                    den += pv
        frac = num / den if den > 0 else (best_i - 0.5) / n_bins
        return frac, best_i, best_p, p_none

    ch = ans_entry.get("choice")
    conf = ans_entry.get("confidence")
    if isinstance(ch, str) and ch.startswith(prefix) and ch[len(prefix) :].isdigit():
        idx = int(ch[len(prefix) :])
        if 1 <= idx <= n_bins:
            return (
                (idx - 0.5) / n_bins,
                idx,
                float(conf) if isinstance(conf, (int, float)) else None,
                0.0,
            )
    return None, None, None, 1.0


def parse_grid2d_soft_point(
    ans_entry: dict[str, Any] | None,
    box: list[int],
    *,
    cols: int = 3,
    rows: int = 3,
    none_cutoff: float = 0.50,
    neighbor_min_p: float = 0.12,
    neighbor_rel_ratio: float = 0.20,
) -> tuple[list[int] | None, int | None, float | None, float]:
    """Decode numbered 2D grid (g1..gN) via local 3x3 neighborhood probability-weighted centroid."""
    if not ans_entry:
        return None, None, None, 1.0
    probs = ans_entry.get("probabilities") or {}
    p_none = float(probs.get("none", 0.0))
    n_cells = cols * rows
    mw = box[2] - box[0]
    mh = box[3] - box[1]

    if probs:
        valid = {i: float(probs.get(f"g{i}", 0.0)) for i in range(1, n_cells + 1)}
        if p_none >= none_cutoff or sum(valid.values()) <= 0.0:
            return None, None, None, p_none
        best_i = max(valid, key=lambda k: valid[k])
        best_p = valid[best_i]
        br, bc = divmod(best_i - 1, cols)
        fx_num = fy_num = den = 0.0
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                nr, nc = br + dr, bc + dc
                if 0 <= nr < rows and 0 <= nc < cols:
                    idx = nr * cols + nc + 1
                    pv = valid[idx]
                    if idx == best_i or (pv >= neighbor_min_p and pv >= best_p * neighbor_rel_ratio):
                        fx_num += pv * ((nc + 0.5) / cols)
                        fy_num += pv * ((nr + 0.5) / rows)
                        den += pv
        fx = fx_num / den if den > 0 else (bc + 0.5) / cols
        fy = fy_num / den if den > 0 else (br + 0.5) / rows
        pt = [int(round(box[0] + fx * mw)), int(round(box[1] + fy * mh))]
        return pt, best_i, best_p, p_none

    ch = ans_entry.get("choice")
    conf = ans_entry.get("confidence")
    if isinstance(ch, str) and ch.startswith("g") and ch[1:].isdigit():
        idx = int(ch[1:])
        if 1 <= idx <= n_cells:
            br, bc = divmod(idx - 1, cols)
            pt = [int(round(box[0] + (bc + 0.5) / cols * mw)), int(round(box[1] + (br + 0.5) / rows * mh))]
            return pt, idx, float(conf) if isinstance(conf, (int, float)) else None, 0.0
    return None, None, None, 1.0


def should_trigger_contradiction_fallback(
    s1_vis: float | None,
    s2_ran: bool,
    s2_pt: list[int] | None,
) -> bool:
    """Detect Stage-1 vs Stage-2 contradiction (high S1 presence confidence, yet S2 cropped window empty)."""
    return bool(s2_ran and s2_pt is None and s1_vis is not None and s1_vis >= CONTRADICTION_S1_VIS_MIN)


def _parse_noul(answers: dict[str, Any], name: str = "visible") -> tuple[float | None, float | None]:
    ans = (answers or {}).get(name) or {}
    val = ans.get("noul")
    conf = ans.get("confidence")
    return (
        float(val) if isinstance(val, (int, float)) else None,
        float(conf) if isinstance(conf, (int, float)) else None,
    )


def _parse_choice(answers: dict[str, Any], name: str, valid_keys: set[str]) -> tuple[str | None, float | None]:
    ans = (answers or {}).get(name) or {}
    ch = ans.get("choice")
    conf = ans.get("confidence")
    if ch not in valid_keys:
        return None, float(conf) if isinstance(conf, (int, float)) else None
    return ch, (float(conf) if isinstance(conf, (int, float)) else None)


def _grid_choice_question(
    instruction: str,
    cells: list[dict[str, Any]],
    rows: int,
    cols: int,
    *,
    dual_view: bool = False,
) -> dict[str, Any]:
    prefix = "图2中" if dual_view else ""
    criteria = {c["id"]: f"{prefix}第{c['row']}行、第{c['column']}列的格子。" for c in cells}
    criteria["none"] = (
        "目标不在图1红框放大的图2区域内，或目标在图中不可见。"
        if dual_view
        else "目标在图中不可见或不存在。"
    )
    if dual_view:
        inst_text = (
            f"任务：{instruction} "
            f"请结合图1的全局上下文，在图2（{rows}行{cols}列，行从上到下、列从左到右均从1开始）中"
            "选择目标控件内部点击点所在的格子；若目标不在红框范围内或不可见，选择none。"
        )
    else:
        inst_text = (
            f"任务：{instruction} "
            f"选择目标控件内部点击点所在的网格。网格共{rows}行{cols}列，行从上到下(1-{rows})、列从左到右(1-{cols})。"
            "优先选择控件内部中心区域的格子；若目标不在图中，选择none。"
        )
    return {"type": "choice", "instructions": inst_text, "criteria": criteria}


# ---------------------------------------------------------------------------
# Pluggable Locator Backends
# ---------------------------------------------------------------------------


@dataclass
class LocateResult:
    found: bool
    backend: str
    point_px: list[int] | None = None
    point_norm: list[float] | None = None
    confidence: float | None = None
    api_calls: int = 0
    input_tokens: int = 0
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    api_ok: bool = True
    artifacts: dict[str, str] = field(default_factory=dict)
    trace: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


class LocatorBackend(Protocol):
    name: str

    def locate(
        self,
        image: Image.Image,
        locator: Locator,
        *,
        recorder: RunRecorder | None = None,
        media: MediaStore | None = None,
    ) -> LocateResult: ...


class CoordLocatorBackend:
    """Direct normalized [0, 1000] coordinate pass-through (supports full screen or crop_zoom coord_frame)."""

    name = "coord"

    def locate(
        self,
        image: Image.Image,
        locator: Locator,
        *,
        recorder: RunRecorder | None = None,
        media: MediaStore | None = None,
    ) -> LocateResult:
        if locator.x is None or locator.y is None:
            raise TocoValidationError("CoordLocatorBackend requires x and y")
        if locator.coord_frame:
            if media is None:
                raise TocoValidationError("`coord_frame` requires an active MediaStore")
            full_x, full_y, meta = media.map_crop_point_to_full_norm(
                locator.coord_frame,
                locator.x,
                locator.y,
                current_size=image.size,
            )
            px, py = norm_to_pixel(full_x, full_y, image.size)
            return LocateResult(
                found=True,
                backend="coord_crop",
                point_px=[px, py],
                point_norm=[round(full_x, 1), round(full_y, 1)],
                confidence=1.0,
                trace={
                    "source": "coord_crop",
                    "coord_frame": locator.coord_frame,
                    "local_norm": [round(float(locator.x), 1), round(float(locator.y), 1)],
                    "full_box_norm": [round(float(v), 2) for v in meta["full_box_norm"]],
                    "zoom_depth": meta["depth"],
                },
            )
        px, py = norm_to_pixel(locator.x, locator.y, image.size)
        return LocateResult(
            found=True,
            backend=self.name,
            point_px=[px, py],
            point_norm=[round(float(locator.x), 1), round(float(locator.y), 1)],
            confidence=1.0,
            trace={"source": "direct_coord"},
        )


class Decision1LocatorBackend:
    """Production `d1_expand_v2_guarded` visual locator powered by the Decision model."""

    name = "decision_expand_v2_guarded"

    def __init__(self, client: DecisionClient, *, model: str = "gemini-decision-2"):
        self.client = client
        self.model = model

    def _call_decision(
        self,
        payload: dict[str, Any],
        *,
        recorder: RunRecorder | None,
    ) -> dict[str, Any]:
        res = self.client.create_decision(payload)
        api_ok = bool(res.get("api_ok"))
        in_tok = int((res.get("response") or {}).get("usage", {}).get("total_input_tokens", 0)) if api_ok else 0
        lat = float(res.get("latency_ms", 0.0))
        cost = in_tok * DECISION_INPUT_PRICE_PER_MILLION / 1_000_000.0
        if recorder is not None:
            recorder.record_model_call(
                model=self.model,
                endpoint="/v1beta/decisions",
                input_tokens=in_tok,
                output_tokens=0,
                latency_ms=lat,
                cost_usd=cost,
                api_ok=api_ok,
                http_status=res.get("http_status"),
            )
        return res

    def _stage1_ortho_5x11_v2(
        self,
        image: Image.Image,
        inst: str,
        *,
        recorder: RunRecorder | None,
        media: MediaStore | None,
    ) -> dict[str, Any]:
        rendered1, _, _ = draw_grid(image, 5, 11)
        col_crit = {f"c{c}": f"第{c}列。" for c in range(1, 6)}
        col_crit["none"] = "目标不存在或不可见。"
        row_crit = {f"r{r}": f"第{r}行。" for r in range(1, 12)}
        row_crit["none"] = "目标不存在或不可见。"
        edge_tip = "若目标被屏幕边缘裁切掉一部分或压在网格线上，只要仍可见并可点击，也请选择它所在的列/行，不要轻易选none。"
        q1 = {
            "visible": {
                "type": "noul",
                "instructions": f"任务：{inst}。请判断目标控件的有效可点击区域是否在当前手机屏幕中存在且可见（即使紧贴边缘只露出一部分也算存在）？",
            },
            "col": {
                "type": "choice",
                "instructions": f"任务：{inst}。图中叠加了11行5列网格，上下边框标有列号(1到5，从左到右)。请选择目标控件所在的列号；{edge_tip}",
                "criteria": col_crit,
            },
            "row": {
                "type": "choice",
                "instructions": f"任务：{inst}。图中叠加了11行5列网格，左右边框标有行号(1到11，从上到下)。请选择目标控件所在的行号；{edge_tip}",
                "criteria": row_crit,
            },
        }
        payload = {"model": self.model, "input": [img_part(rendered1, "medium")], "questions": q1}

        def _exec() -> dict[str, Any]:
            r1 = self._call_decision(payload, recorder=recorder)
            api_ok = bool(r1.get("api_ok"))
            in_tok = int((r1.get("response") or {}).get("usage", {}).get("total_input_tokens", 0)) if api_ok else 0
            ans1 = (r1.get("response") or {}).get("answers", {}) if api_ok else {}
            vis1, vis1_conf = _parse_noul(ans1, "visible")
            fx, c_idx, c_p, c_none = parse_axis_soft_index(ans1.get("col"), "c", 5, none_cutoff=0.50)
            fy, r_idx, r_p, r_none = parse_axis_soft_index(ans1.get("row"), "r", 11, none_cutoff=0.50)

            passed = api_ok and (vis1 is None or vis1 >= STAGE1_VIS_THRESHOLD) and fx is not None and fy is not None
            w, h = image.size
            center_pt = [
                max(0, min(w - 1, int(round(fx * w)))),
                max(0, min(h - 1, int(round(fy * h)))),
            ] if passed else None
            artifacts: dict[str, str] = {}
            if media is not None:
                mid, _, _ = media.save_image(rendered1, tag="d1_s1_grid")
                artifacts["stage1_grid_id"] = mid
            return {
                "api_ok": api_ok,
                "in_tok": in_tok,
                "latency_ms": float(r1.get("latency_ms", 0.0)),
                "vis1": vis1,
                "vis1_conf": vis1_conf,
                "col1": f"c{c_idx}" if c_idx else "none",
                "col1_conf": c_p,
                "col1_none_p": round(c_none, 3),
                "row1": f"r{r_idx}" if r_idx else "none",
                "row1_conf": r_p,
                "row1_none_p": round(r_none, 3),
                "passed": passed,
                "center_pt": center_pt,
                "artifacts": artifacts,
            }

        if recorder is None:
            return _exec()
        with recorder.span(kind="substep", name="d1.stage1_ortho_5x11", input_data={"instruction": inst}) as sp:
            out = _exec()
            sp.status = "ok" if out["api_ok"] else "error"
            sp.summary = (
                f"S1 vis={out['vis1']} col={out['col1']} row={out['row1']} -> {out['center_pt']}"
                if out["passed"]
                else f"S1 abstained (vis={out['vis1']}, col={out['col1']}, row={out['row1']})"
            )
            sp.output = {k: v for k, v in out.items() if k != "artifacts"}
            sp.artifacts = out["artifacts"]
            return out

    def _stage2_adaptive_ortho7_soft(
        self,
        image: Image.Image,
        inst: str,
        roi_box: list[int],
        *,
        recorder: RunRecorder | None,
        media: MediaStore | None,
    ) -> dict[str, Any]:
        strip_img, _ = render_wide_strip_with_roi(image, roi_box)
        grid_img, pal = render_adaptive_grid(image, roi_box, 7, 7, target_size=630, numbered_cells=False)

        col_crit = {f"c{c}": f"图2第{c}列。" for c in range(1, 8)}
        col_crit["none"] = "红框内完全不含目标。"
        row_crit = {f"r{r}": f"图2第{r}行。" for r in range(1, 8)}
        row_crit["none"] = "红框内完全不含目标。"

        ctx = (
            "图1是同行宽幅上下文（完整保留整行文字，亮红框标出当前局部放大区域）；"
            "图2是红框内放大后的7行7列网格（上下标列号1-7，左右标行号1-7，均从1开始）。"
            "请先看图1确认目标与周围文字/图标的相对关系，再在图2中选出能成功点击到该目标的列与行"
            "（若指定图标/开关，以图标图形或开关滑块本体为准；若目标跨在分界线上或仅部分露出，请直接选择能点中目标的位置，不要选none；红框内完全不含目标才选none）。"
        )
        qs = {
            "visible": {"type": "noul", "instructions": f"任务：{inst}。红框内是否包含该目标控件的有效可点击部分？"},
            "col": {"type": "choice", "instructions": f"任务：{inst}。{ctx}请选出能点击到目标的列号（1-7）。", "criteria": col_crit},
            "row": {"type": "choice", "instructions": f"任务：{inst}。{ctx}请选出能点击到目标的行号（1-7）。", "criteria": row_crit},
        }
        blocks = [
            {"type": "text", "text": "【图1（缩放前 · 同行宽幅上下文）】亮红框标出局部放大区域："},
            img_part(strip_img, "medium"),
            {"type": "text", "text": "【图2（缩放后 · 红框内 7×7 精细网格）】请选出能点击到目标的列号与行号："},
            img_part(grid_img, "medium"),
        ]
        payload = {"model": self.model, "input": blocks, "questions": qs}

        def _exec() -> dict[str, Any]:
            res = self._call_decision(payload, recorder=recorder)
            api_ok = bool(res.get("api_ok"))
            in_tok = int((res.get("response") or {}).get("usage", {}).get("total_input_tokens", 0)) if api_ok else 0
            ans = (res.get("response") or {}).get("answers", {}) if api_ok else {}
            vis, vis_conf = _parse_noul(ans, "visible")
            fx, c_idx, c_p, c_none = parse_axis_soft_index(ans.get("col"), "c", 7, none_cutoff=0.50)
            fy, r_idx, r_p, r_none = parse_axis_soft_index(ans.get("row"), "r", 7, none_cutoff=0.50)

            pt = None
            if api_ok and fx is not None and fy is not None:
                mw = roi_box[2] - roi_box[0]
                mh = roi_box[3] - roi_box[1]
                w, h = image.size
                pt = [
                    max(0, min(w - 1, int(round(roi_box[0] + fx * mw)))),
                    max(0, min(h - 1, int(round(roi_box[1] + fy * mh)))),
                ]
            artifacts: dict[str, str] = {}
            if media is not None:
                s_id, _, _ = media.save_image(strip_img, tag="d1_s2_strip")
                g_id, _, _ = media.save_image(grid_img, tag="d1_s2_grid")
                artifacts["stage2_strip_id"] = s_id
                artifacts["stage2_grid_id"] = g_id
            return {
                "api_ok": api_ok,
                "in_tok": in_tok,
                "latency_ms": float(res.get("latency_ms", 0.0)),
                "palette": pal["name"],
                "vis": vis,
                "vis_conf": vis_conf,
                "col": f"c{c_idx}" if c_idx else "none",
                "col_conf": c_p,
                "col_none_p": round(c_none, 3),
                "row": f"r{r_idx}" if r_idx else "none",
                "row_conf": r_p,
                "row_none_p": round(r_none, 3),
                "pt": pt,
                "artifacts": artifacts,
            }

        if recorder is None:
            return _exec()
        with recorder.span(
            kind="substep",
            name="d1.stage2_adaptive_ortho7",
            input_data={"roi_box": roi_box, "palette": pal["name"]},
        ) as sp:
            out = _exec()
            sp.status = "ok" if out["api_ok"] else "error"
            sp.summary = (
                f"S2 ({out['palette']}) col={out['col']} row={out['row']} -> {out['pt']}"
                if out["pt"] is not None
                else f"S2 ({out['palette']}) abstained"
            )
            sp.output = {k: v for k, v in out.items() if k != "artifacts"}
            sp.artifacts = out["artifacts"]
            return out

    def _fallback_zoom_3stage(
        self,
        image: Image.Image,
        inst: str,
        *,
        recorder: RunRecorder | None,
    ) -> dict[str, Any]:
        """2D progressive zoom fallback (2x3 -> 3x3 + minimap -> 5x5 + minimap) for S1/S2 contradiction."""
        w, h = image.size

        def _exec() -> dict[str, Any]:
            rendered1, cells1, _ = draw_grid(image, 2, 3)
            q_sel1 = _grid_choice_question(inst, cells1, 3, 2, dual_view=False)
            q1 = {
                "visible": {"type": "noul", "instructions": f"任务：{inst}。请判断目标控件是否在当前手机屏幕中真实存在且可见？"},
                "select": q_sel1,
            }
            r1 = self._call_decision(
                {"model": self.model, "input": [img_part(rendered1, "medium")], "questions": q1},
                recorder=recorder,
            )
            calls = 1
            total_lat = float(r1.get("latency_ms", 0.0))
            api_ok = bool(r1.get("api_ok"))
            in_tok = int((r1.get("response") or {}).get("usage", {}).get("total_input_tokens", 0)) if api_ok else 0
            ans1 = (r1.get("response") or {}).get("answers", {}) if api_ok else {}
            vis1, vis1_conf = _parse_noul(ans1, "visible")
            c1, conf1 = _parse_choice(ans1, "select", set(q_sel1["criteria"].keys()))

            pt = None
            vp0 = [0, 0, w, h]
            vp1 = vp2 = None
            vis2 = vis2_conf = c2 = conf2 = None
            vis3 = vis3_conf = c3 = conf3 = None

            if api_ok and (vis1 is None or vis1 >= STAGE1_VIS_THRESHOLD) and c1 not in (None, "none"):
                vp1 = zoom_viewport_step(vp0, 2, 3, c1, 0.25, image.size)
                mini2 = overview_with_roi(image, vp1)
                crop2, cells2, _ = draw_grid(image.crop(tuple(vp1)), 3, 3)
                q_sel2 = _grid_choice_question(inst, cells2, 3, 3, dual_view=True)
                q2 = {
                    "visible": {"type": "noul", "instructions": f"任务：{inst}。目标控件是否出现在图1红框对应的图2放大区域中？"},
                    "select": q_sel2,
                }
                in2 = [
                    {"type": "text", "text": "【图1（全局定位参考）】完整屏幕，亮红框标出了放大的局部范围："},
                    img_part(mini2, "low"),
                    {"type": "text", "text": "【图2（红框放大图，3行3列）】请在该图网格中选择目标所在位置："},
                    img_part(crop2, "medium"),
                ]
                r2 = self._call_decision({"model": self.model, "input": in2, "questions": q2}, recorder=recorder)
                calls += 1
                total_lat += float(r2.get("latency_ms", 0.0))
                api_ok = api_ok and bool(r2.get("api_ok"))
                if r2.get("api_ok"):
                    in_tok += int((r2.get("response") or {}).get("usage", {}).get("total_input_tokens", 0))
                    ans2 = (r2.get("response") or {}).get("answers", {})
                    vis2, vis2_conf = _parse_noul(ans2, "visible")
                    c2, conf2 = _parse_choice(ans2, "select", set(q_sel2["criteria"].keys()))

                if api_ok and c2 not in (None, "none"):
                    vp2 = zoom_viewport_step(vp1, 3, 3, c2, 0.25, image.size)
                    mini3 = overview_with_roi(image, vp2)
                    crop3, cells3, _ = draw_grid(image.crop(tuple(vp2)), 5, 5)
                    q_sel3 = _grid_choice_question(inst, cells3, 5, 5, dual_view=True)
                    q3 = {
                        "visible": {"type": "noul", "instructions": f"任务：{inst}。目标控件的精确点击点是否出现在图1红框对应的图2放大区域中？"},
                        "select": q_sel3,
                    }
                    in3 = [
                        {"type": "text", "text": "【图1（全局定位参考）】完整屏幕，亮红框标出了当前进一步放大的局部范围："},
                        img_part(mini3, "low"),
                        {"type": "text", "text": "【图2（红框精细放大图，5行5列）】请在图2网格中选择最终点击位置："},
                        img_part(crop3, "medium"),
                    ]
                    r3 = self._call_decision({"model": self.model, "input": in3, "questions": q3}, recorder=recorder)
                    calls += 1
                    total_lat += float(r3.get("latency_ms", 0.0))
                    api_ok = api_ok and bool(r3.get("api_ok"))
                    if r3.get("api_ok"):
                        in_tok += int((r3.get("response") or {}).get("usage", {}).get("total_input_tokens", 0))
                        ans3 = (r3.get("response") or {}).get("answers", {})
                        vis3, vis3_conf = _parse_noul(ans3, "visible")
                        c3, conf3 = _parse_choice(ans3, "select", set(q_sel3["criteria"].keys()))
                        if c3 not in (None, "none"):
                            sel3 = next(c for c in cells3 if c["id"] == c3)
                            raw_pt = map_local_point(box_center(sel3["bounds"]), vp2)
                            pt = [max(0, min(w - 1, raw_pt[0])), max(0, min(h - 1, raw_pt[1]))]

            valid_confs = [
                float(v)
                for v in (vis1_conf, conf1, vis2_conf, conf2, vis3_conf, conf3)
                if isinstance(v, (int, float))
            ]
            return {
                "point_pixel": pt,
                "confidence": round(min(valid_confs), 4) if pt is not None and valid_confs else None,
                "api_calls": calls,
                "input_tokens": in_tok,
                "latency_ms": round(total_lat, 2),
                "api_ok": api_ok,
                "trace": {
                    "vis1": vis1,
                    "c1": c1,
                    "vp1": vp1,
                    "vis2": vis2,
                    "c2": c2,
                    "vp2": vp2,
                    "vis3": vis3,
                    "c3": c3,
                },
            }

        if recorder is None:
            return _exec()
        with recorder.span(kind="substep", name="d1.fallback_zoom_3stage", input_data={"instruction": inst}) as sp:
            out = _exec()
            sp.status = "ok" if out["api_ok"] else "error"
            sp.summary = f"Fallback zoom3 -> {out['point_pixel']} (calls={out['api_calls']})"
            sp.output = out
            return out

    def locate(
        self,
        image: Image.Image,
        locator: Locator,
        *,
        recorder: RunRecorder | None = None,
        media: MediaStore | None = None,
    ) -> LocateResult:
        inst = locator.resolved_instruction()
        rgb = image.convert("RGB")

        s1 = self._stage1_ortho_5x11_v2(rgb, inst, recorder=recorder, media=media)
        calls = 1
        in_tok = s1["in_tok"]
        total_lat = s1["latency_ms"]
        api_ok = s1["api_ok"]
        confs: list[float | None] = [s1["vis1_conf"], s1["col1_conf"], s1["row1_conf"]]
        artifacts: dict[str, str] = dict(s1["artifacts"])

        pt: list[int] | None = None
        roi2: list[int] | None = None
        s2: dict[str, Any] | None = None
        if s1["passed"] and s1["center_pt"] is not None:
            roi2 = compute_micro_box(rgb.size, s1["center_pt"])
            s2 = self._stage2_adaptive_ortho7_soft(rgb, inst, roi2, recorder=recorder, media=media)
            calls += 1
            in_tok += s2["in_tok"]
            total_lat += s2["latency_ms"]
            api_ok = api_ok and s2["api_ok"]
            confs.extend([s2["vis_conf"], s2["col_conf"], s2["row_conf"]])
            artifacts.update(s2["artifacts"])
            pt = s2["pt"]

        triggered = should_trigger_contradiction_fallback(s1.get("vis1"), s2 is not None, pt)
        trace: dict[str, Any] = {
            "instruction": inst,
            "s1": {k: s1[k] for k in ("vis1", "col1", "row1", "col1_none_p", "row1_none_p", "center_pt")},
            "roi2": roi2,
            "s2": (
                {k: s2[k] for k in ("palette", "vis", "col", "row", "col_none_p", "row_none_p", "pt")}
                if s2
                else None
            ),
            "contradiction_fallback_triggered": triggered,
        }

        confidence: float | None
        if triggered and api_ok:
            fb = self._fallback_zoom_3stage(rgb, inst, recorder=recorder)
            calls += fb["api_calls"]
            in_tok += fb["input_tokens"]
            total_lat += fb["latency_ms"]
            api_ok = api_ok and fb["api_ok"]
            pt = fb["point_pixel"]
            confidence = fb["confidence"]
            trace["fallback_zoom3"] = fb
        else:
            valid_confs = [float(v) for v in confs if isinstance(v, (int, float))]
            confidence = round(min(valid_confs), 4) if pt is not None and valid_confs else None

        pt_norm: list[float] | None = None
        if pt is not None:
            nx, ny = pixel_to_norm(pt[0], pt[1], rgb.size)
            pt_norm = [nx, ny]
            if media is not None:
                cross = render_crosshair_preview(rgb, pt)
                cid, _, _ = media.save_image(cross, tag="d1_hit")
                artifacts["crosshair_preview_id"] = cid

        return LocateResult(
            found=pt is not None and api_ok,
            backend=self.name,
            point_px=pt,
            point_norm=pt_norm,
            confidence=confidence,
            api_calls=calls,
            input_tokens=in_tok,
            latency_ms=round(total_lat, 2),
            cost_usd=in_tok * DECISION_INPUT_PRICE_PER_MILLION / 1_000_000.0,
            api_ok=api_ok,
            artifacts=artifacts,
            trace=trace,
            error=None if api_ok else f"{self.model} API call failed",
        )

    def locate_from_coarse_seed(
        self,
        image: Image.Image,
        locator: Locator,
        *,
        seed_px: list[int],
        s1_vis: float | None = 1.0,
        s1_meta: dict[str, Any] | None = None,
        recorder: RunRecorder | None = None,
        media: MediaStore | None = None,
    ) -> LocateResult:
        """Skip Stage-1 by reusing a fused-prefetch coarse seed and jump straight to Stage-2 7x7 refinement."""
        inst = locator.resolved_instruction()
        rgb = image.convert("RGB")
        roi2 = compute_micro_box(rgb.size, seed_px)
        s2 = self._stage2_adaptive_ortho7_soft(rgb, inst, roi2, recorder=recorder, media=media)
        calls = 1
        in_tok = s2["in_tok"]
        total_lat = s2["latency_ms"]
        api_ok = s2["api_ok"]
        confs: list[float | None] = [s2["vis_conf"], s2["col_conf"], s2["row_conf"]]
        artifacts: dict[str, str] = dict(s2["artifacts"])
        pt: list[int] | None = s2["pt"]

        triggered = should_trigger_contradiction_fallback(s1_vis, True, pt)
        trace: dict[str, Any] = {
            "instruction": inst,
            "prefetched_stage1": True,
            "s1": s1_meta or {"vis1": s1_vis, "center_pt": seed_px},
            "roi2": roi2,
            "s2": {k: s2[k] for k in ("palette", "vis", "col", "row", "col_none_p", "row_none_p", "pt")},
            "contradiction_fallback_triggered": triggered,
        }

        if triggered and api_ok:
            fb = self._fallback_zoom_3stage(rgb, inst, recorder=recorder)
            calls += fb["api_calls"]
            in_tok += fb["input_tokens"]
            total_lat += fb["latency_ms"]
            api_ok = api_ok and fb["api_ok"]
            pt = fb["point_pixel"]
            confidence = fb["confidence"]
            trace["fallback_zoom3"] = fb
        else:
            valid_confs = [float(v) for v in confs if isinstance(v, (int, float))]
            confidence = round(min(valid_confs), 4) if pt is not None and valid_confs else None

        pt_norm: list[float] | None = None
        if pt is not None:
            nx, ny = pixel_to_norm(pt[0], pt[1], rgb.size)
            pt_norm = [nx, ny]
            if media is not None:
                cross = render_crosshair_preview(rgb, pt)
                cid, _, _ = media.save_image(cross, tag="d2_hit_fused")
                artifacts["crosshair_preview_id"] = cid

        return LocateResult(
            found=pt is not None and api_ok,
            backend=f"{self.name}_fused_s2",
            point_px=pt,
            point_norm=pt_norm,
            confidence=confidence,
            api_calls=calls,
            input_tokens=in_tok,
            latency_ms=round(total_lat, 2),
            cost_usd=in_tok * DECISION_INPUT_PRICE_PER_MILLION / 1_000_000.0,
            api_ok=api_ok,
            artifacts=artifacts,
            trace=trace,
            error=None if api_ok else f"{self.model} API call failed",
        )


class OcrLocatorBackend:
    """Zero-cost local OCR exact-text locator backed by unified `toco.tools.ocr_engine` matcher."""

    name = "local_ocr"

    def __init__(self, *, ocr_backend_name: str | None = None, ocr_runner: Any | None = None):
        self.ocr_backend_name = ocr_backend_name
        self.ocr_runner = ocr_runner

    def locate(
        self,
        image: Image.Image,
        locator: Locator,
        *,
        recorder: RunRecorder | None = None,
        media: MediaStore | None = None,
    ) -> LocateResult:
        target = (locator.ocr_text or "").strip()
        if not target:
            raise TocoValidationError("OcrLocatorBackend requires non-empty `ocr_text`")
        target_norm = re.sub(r"\s+", "", target)
        if not target_norm:
            raise TocoValidationError("OcrLocatorBackend requires non-whitespace `ocr_text`")

        t0 = time.perf_counter()
        try:
            from toco.tools.ocr_engine import locate_ocr_exact_on_image

            status, pt_norm, blk, match_mode = locate_ocr_exact_on_image(
                image,
                target,
                ocr_backend=self.ocr_backend_name,
                ocr_runner=self.ocr_runner,
            )
        except Exception as exc:
            lat = round((time.perf_counter() - t0) * 1000.0, 2)
            return LocateResult(
                found=False,
                backend=self.name,
                latency_ms=lat,
                api_ok=True,
                error=f"ocr_runtime_error: {type(exc).__name__}: {exc}",
                trace={"ocr_text": target},
            )

        lat = round((time.perf_counter() - t0) * 1000.0, 2)
        if status == "unique" and pt_norm is not None:
            nx, ny = float(pt_norm[0]), float(pt_norm[1])
            px, py = norm_to_pixel(nx, ny, image.size)
            return LocateResult(
                found=True,
                backend=self.name,
                point_px=[px, py],
                point_norm=[nx, ny],
                confidence=1.0,
                api_calls=0,
                input_tokens=0,
                latency_ms=lat,
                cost_usd=0.0,
                api_ok=True,
                trace={
                    "ocr_text": target,
                    "matched_text": str((blk or {}).get("text") or ""),
                    "match_mode": match_mode,
                },
            )

        match_cnt = int((blk or {}).get("match_count", 0)) if status == "ambiguous" else 0
        err = f"ocr_text_ambiguous:{match_cnt}" if status == "ambiguous" else "ocr_text_not_found"
        return LocateResult(
            found=False,
            backend=self.name,
            latency_ms=lat,
            api_calls=0,
            cost_usd=0.0,
            api_ok=True,
            error=err,
            trace={"ocr_text": target, "matches": match_cnt, "match_mode": match_mode},
        )


class LocatorRegistry:
    """Dispatches Locator specifications to the matching registered LocatorBackend."""

    def __init__(
        self,
        decision_backend: LocatorBackend,
        *,
        ocr_backend: LocatorBackend | None = None,
        ocr_backend_name: str | None = None,
    ):
        self._backends: dict[str, LocatorBackend] = {
            "vision": decision_backend,
            "coord": CoordLocatorBackend(),
            "ocr": ocr_backend if ocr_backend is not None else OcrLocatorBackend(ocr_backend_name=ocr_backend_name),
        }

    def register(self, kind: str, backend: LocatorBackend) -> None:
        self._backends[kind] = backend

    def available_backends(self) -> dict[str, str]:
        return {k: v.name for k, v in self._backends.items()}

    def _run_locate(
        self,
        backend: LocatorBackend,
        image: Image.Image,
        locator: Locator,
        *,
        recorder: RunRecorder | None,
        media: MediaStore | None,
    ) -> LocateResult:
        res = backend.locate(image, locator, recorder=recorder, media=media)
        if (
            locator.kind == "ocr"
            and not res.found
            and (locator.a3 is not None or bool(locator.instruction and locator.instruction.strip()))
            and "vision" in self._backends
        ):
            fallback_loc = Locator(
                kind="vision",
                a3=locator.a3,
                instruction=locator.instruction,
            )
            vres = self._backends["vision"].locate(image, fallback_loc, recorder=recorder, media=media)
            vres.trace = {**dict(vres.trace or {}), "ocr_fallback_reason": res.error or "not_found"}
            return vres
        return res

    def locate(
        self,
        image: Image.Image,
        locator: Locator,
        *,
        recorder: RunRecorder | None = None,
        media: MediaStore | None = None,
    ) -> LocateResult:
        backend = self._backends.get(locator.kind)
        if backend is None:
            raise TocoValidationError(f"Unsupported locator kind: {locator.kind!r}")

        if recorder is None:
            return self._run_locate(backend, image, locator, recorder=None, media=media)

        with recorder.span(
            kind="substep",
            name=f"locate.{locator.kind}",
            input_data=locator.model_dump(exclude_none=True),
        ) as sp:
            res = self._run_locate(backend, image, locator, recorder=recorder, media=media)
            if not res.api_ok:
                sp.status = "error"
            elif res.found:
                sp.status = "ok"
            else:
                sp.status = "not_found"
            sp.summary = (
                f"{res.backend} -> norm={res.point_norm} px={res.point_px} conf={res.confidence}"
                if res.found
                else f"{res.backend} -> not_found ({res.error or 'abstained'})"
            )
            sp.output = {
                "found": res.found,
                "backend": res.backend,
                "point_px": res.point_px,
                "point_norm": res.point_norm,
                "confidence": res.confidence,
                "api_calls": res.api_calls,
                "input_tokens": res.input_tokens,
                "cost_usd": round(res.cost_usd, 6),
                "trace": res.trace,
            }
            sp.artifacts = dict(res.artifacts)
            return res
