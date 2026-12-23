"""Three-coordinate-space mapper: Phone Content Crop <-> HDMI 1920x1080 <-> HID 0..10800."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
from typing import Literal

from .protocol import TOUCH_LOGICAL_MAX_X, TOUCH_LOGICAL_MAX_Y


@dataclass(slots=True)
class CalibrationProfile:
    """Mapping between normalized phone content [0..1000], HDMI canvas, and HID logical coords."""

    mode: Literal["external_viewport", "internal_viewport"] = "external_viewport"
    hdmi_width: int = 1920
    hdmi_height: int = 1080
    # Valid phone content region inside the 1920x1080 HDMI frame (Pixel 8a portrait default: [717..1203, 0..1080])
    crop_x0: int = 717
    crop_y0: int = 0
    crop_x1: int = 1203
    crop_y1: int = 1080
    # Corresponding HID logical coordinates (0..10800) for phone top-left (0,0) and bottom-right (1000,1000)
    hid_x_min: float = 717.0 * TOUCH_LOGICAL_MAX_X / 1920.0   # ~4033.125
    hid_x_max: float = 1203.0 * TOUCH_LOGICAL_MAX_X / 1920.0  # ~6766.875
    hid_y_min: float = 0.0
    hid_y_max: float = float(TOUCH_LOGICAL_MAX_Y)
    # Logical screen size reported to Toco upper layers
    phone_width: int = 1080
    phone_height: int = 2400
    # Pre-calibrated 3-button system navigation bar centroids in normalized [0..1000] space
    # Measured empirically on Pixel 8a (Android 17) 3-button navbar: 0 VLM calls, ~80ms direct tap
    nav_back_norm: tuple[float, float] = (254.6, 973.5)
    nav_home_norm: tuple[float, float] = (498.6, 973.6)
    nav_recent_norm: tuple[float, float] = (746.1, 973.6)
    nav_tap_jitter_norm: float = 4.0

    @classmethod
    def for_pixel8a_external(cls) -> "CalibrationProfile":
        return cls()

    @classmethod
    def for_internal_direct(cls, phone_width: int = 1080, phone_height: int = 2400) -> "CalibrationProfile":
        return cls(
            mode="internal_viewport",
            hid_x_min=0.0,
            hid_x_max=float(TOUCH_LOGICAL_MAX_X),
            hid_y_min=0.0,
            hid_y_max=float(TOUCH_LOGICAL_MAX_Y),
            phone_width=phone_width,
            phone_height=phone_height,
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "CalibrationProfile":
        data = json.loads(path.read_text(encoding="utf-8"))
        for k in ("nav_back_norm", "nav_home_norm", "nav_recent_norm"):
            if k in data and isinstance(data[k], list):
                data[k] = (float(data[k][0]), float(data[k][1]))
        return cls(**data)


class CoordinateMapper:
    """Converts normalized [0..1000] or phone pixel coordinates to HID logical coordinates (0..10800)."""

    def __init__(self, profile: CalibrationProfile | None = None) -> None:
        self.profile = profile or CalibrationProfile.for_pixel8a_external()

    def norm_to_hid(self, x_norm: float, y_norm: float) -> tuple[int, int]:
        u = max(0.0, min(1.0, float(x_norm) / 1000.0))
        v = max(0.0, min(1.0, float(y_norm) / 1000.0))
        hx = self.profile.hid_x_min + u * (self.profile.hid_x_max - self.profile.hid_x_min)
        hy = self.profile.hid_y_min + v * (self.profile.hid_y_max - self.profile.hid_y_min)
        return (
            max(0, min(TOUCH_LOGICAL_MAX_X, int(round(hx)))),
            max(0, min(TOUCH_LOGICAL_MAX_Y, int(round(hy)))),
        )

    def px_to_hid(self, x_px: int, y_px: int) -> tuple[int, int]:
        u = max(0.0, min(1.0, float(x_px) / max(1, self.profile.phone_width)))
        v = max(0.0, min(1.0, float(y_px) / max(1, self.profile.phone_height)))
        return self.norm_to_hid(u * 1000.0, v * 1000.0)

    def hdmi_px_to_hid(self, hx_px: float, hy_px: float) -> tuple[int, int]:
        u = max(0.0, min(1.0, float(hx_px) / max(1, self.profile.hdmi_width)))
        v = max(0.0, min(1.0, float(hy_px) / max(1, self.profile.hdmi_height)))
        return (
            max(0, min(TOUCH_LOGICAL_MAX_X, int(round(u * TOUCH_LOGICAL_MAX_X)))),
            max(0, min(TOUCH_LOGICAL_MAX_Y, int(round(v * TOUCH_LOGICAL_MAX_Y)))),
        )
