"""Canonical coordinate conversion between normalized [0, 1000] and physical pixels.

Single source of truth: strictly validates bounds and never silently clamps invalid input.
"""
from __future__ import annotations

import math

from toco.core.types import TocoValidationError

NORM_MAX = 1000.0


def validate_screen_size(size: tuple[int, int]) -> tuple[int, int]:
    w, h = int(size[0]), int(size[1])
    if w < 100 or h < 100:
        raise TocoValidationError(f"Invalid screen dimensions: {size!r} (expected >= 100x100)")
    return w, h


def validate_norm_point(x: float, y: float) -> tuple[float, float]:
    fx, fy = float(x), float(y)
    if not (math.isfinite(fx) and math.isfinite(fy)):
        raise TocoValidationError(f"Coordinates must be finite numbers, got ({x!r}, {y!r})")
    if not (0.0 <= fx <= NORM_MAX and 0.0 <= fy <= NORM_MAX):
        raise TocoValidationError(
            f"Normalized coordinate ({fx}, {fy}) out of bounds [0, {int(NORM_MAX)}]"
        )
    return fx, fy


def validate_norm_box(box_norm: tuple[float, float, float, float] | list[float]) -> tuple[float, float, float, float]:
    if len(box_norm) != 4:
        raise TocoValidationError(f"Expected 4 box coordinates [x0, y0, x1, y1], got {len(box_norm)}")
    x0, y0 = validate_norm_point(box_norm[0], box_norm[1])
    x1, y1 = validate_norm_point(box_norm[2], box_norm[3])
    if x1 <= x0 or y1 <= y0:
        raise TocoValidationError(f"Invalid box ordering [x0, y0, x1, y1]: {[x0, y0, x1, y1]}")
    return x0, y0, x1, y1


def norm_to_pixel(x: float, y: float, size: tuple[int, int]) -> tuple[int, int]:
    """Convert normalized [0, 1000] point to valid physical pixel index [0, w-1] x [0, h-1]."""
    fx, fy = validate_norm_point(x, y)
    w, h = validate_screen_size(size)
    px = int(round((fx / NORM_MAX) * (w - 1)))
    py = int(round((fy / NORM_MAX) * (h - 1)))
    return px, py


def pixel_to_norm(px: int, py: int, size: tuple[int, int]) -> tuple[float, float]:
    """Convert physical pixel coordinate [0, w-1] x [0, h-1] to normalized [0, 1000]."""
    w, h = validate_screen_size(size)
    ix, iy = int(px), int(py)
    if not (0 <= ix < w and 0 <= iy < h):
        raise TocoValidationError(f"Pixel coordinate ({ix}, {iy}) out of screen bounds {w}x{h}")
    nx = round((ix / (w - 1)) * NORM_MAX, 1)
    ny = round((iy / (h - 1)) * NORM_MAX, 1)
    return nx, ny


def norm_box_to_pixel(box_norm: tuple[float, float, float, float] | list[float], size: tuple[int, int]) -> list[int]:
    """Convert normalized [x0, y0, x1, y1] crop box to pixel box [x0, y0, x1, y1] suitable for PIL.Image.crop."""
    x0, y0, x1, y1 = validate_norm_box(box_norm)
    w, h = validate_screen_size(size)
    px0 = int(round((x0 / NORM_MAX) * w))
    py0 = int(round((y0 / NORM_MAX) * h))
    px1 = int(round((x1 / NORM_MAX) * w))
    py1 = int(round((y1 / NORM_MAX) * h))
    px0 = max(0, min(w - 1, px0))
    py0 = max(0, min(h - 1, py0))
    px1 = max(px0 + 1, min(w, px1))
    py1 = max(py0 + 1, min(h, py1))
    return [px0, py0, px1, py1]


def pixel_box_to_norm(box_px: list[int] | tuple[int, int, int, int], size: tuple[int, int]) -> list[float]:
    """Convert pixel box [x0, y0, x1, y1] to normalized [0, 1000] box."""
    w, h = validate_screen_size(size)
    x0, y0, x1, y1 = (int(v) for v in box_px)
    if not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h):
        raise TocoValidationError(f"Pixel box {box_px} out of bounds for {w}x{h}")
    return [
        round((x0 / w) * NORM_MAX, 1),
        round((y0 / h) * NORM_MAX, 1),
        round((x1 / w) * NORM_MAX, 1),
        round((y1 / h) * NORM_MAX, 1),
    ]
