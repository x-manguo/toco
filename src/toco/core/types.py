"""Core data contracts and error hierarchy for Toco."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
import math
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class TocoError(Exception):
    """Base error for all Toco runtime failures."""

    error_code: str = "toco_error"


class TocoValidationError(TocoError):
    error_code = "validation_error"


class DeviceError(TocoError):
    error_code = "device_error"


class DeviceNotFoundError(DeviceError):
    error_code = "device_not_found"


class DeviceBusyError(DeviceError):
    error_code = "device_busy"


class BridgeError(DeviceError):
    error_code = "bridge_error"


class ModelGatewayError(TocoError):
    error_code = "model_gateway_error"


class NotImplementedStrategyError(TocoError):
    error_code = "not_implemented"


class DeviceCapability(str, Enum):
    SCREENSHOT = "screenshot"
    TAP = "tap"
    LONG_PRESS = "long_press"
    SWIPE = "swipe"
    PRESS_KEY = "press_key"
    PASTE = "paste"
    CLIPBOARD_BRIDGE = "clipboard_bridge"
    FOREGROUND_APP = "foreground_app"
    # Reserved for M1 streaming touch (touch_down / touch_move / touch_up)
    STREAM_TOUCH = "stream_touch"


class DeviceIdentity(BaseModel):
    driver: str
    serial: str
    model: str
    manufacturer: str = ""
    android_version: str = ""
    logical_display_id: str = "0"
    physical_display_id: str = ""
    screen_width: int
    screen_height: int
    capabilities: list[DeviceCapability] = Field(default_factory=list)


class A3Spec(BaseModel):
    """Structured A3 visual locator specification validated in empirical ablations.

    Combines concrete visual appearance + relative spatial anchor + optional sub-target hint.
    """

    visual_appearance: str = Field(..., min_length=1, description="控件外观：文字、图标形状、颜色、形态")
    relative_anchor: str = Field(..., min_length=1, description="相对定位锚点：所在行、相邻元素、屏幕区域")
    click_target_hint: str | None = Field(
        default=None,
        description="可选：复合控件中的具体落点（如「右侧开关滑块」「铅笔图标本体」）",
    )

    def to_instruction(self) -> str:
        va = self.visual_appearance.strip()
        ra = self.relative_anchor.strip()
        parts = [f"点击位于{ra}的{va}"]
        if self.click_target_hint and self.click_target_hint.strip():
            parts.append(f"（落点优先选择：{self.click_target_hint.strip()}）")
        return "".join(parts)


class Locator(BaseModel):
    """Unified control locator supporting visual A3, direct coord, and reserved M1+ strategies."""

    kind: Literal["vision", "coord", "ocr", "local_model"] = "vision"
    a3: A3Spec | None = None
    instruction: str | None = None
    x: float | None = None
    y: float | None = None
    coord_frame: str | None = None
    ocr_text: str | None = None

    @model_validator(mode="after")
    def _validate_fields(self) -> "Locator":
        if self.coord_frame is not None and self.kind != "coord":
            raise ValueError("`coord_frame` can only be used with coordinate locators (x, y)")
        if self.kind in ("vision", "local_model"):
            if self.a3 is None and not (self.instruction and self.instruction.strip()):
                raise ValueError(f"Locator kind={self.kind!r} requires `a3` or non-empty `instruction`")
        elif self.kind == "coord":
            if self.x is None or self.y is None:
                raise ValueError("Locator kind='coord' requires both `x` and `y` in [0, 1000]")
            if not (math.isfinite(self.x) and math.isfinite(self.y)):
                raise ValueError("Locator coord x/y must be finite numbers")
            if not (0.0 <= self.x <= 1000.0 and 0.0 <= self.y <= 1000.0):
                raise ValueError(f"Locator coord ({self.x}, {self.y}) must be within [0, 1000]")
        elif self.kind == "ocr":
            if not (self.ocr_text and self.ocr_text.strip()):
                raise ValueError("Locator kind='ocr' requires non-empty `ocr_text`")
        return self

    def resolved_instruction(self) -> str:
        if self.a3 is not None:
            return self.a3.to_instruction()
        if self.instruction and self.instruction.strip():
            return self.instruction.strip()
        if self.ocr_text and self.ocr_text.strip():
            return f"点击文字「{self.ocr_text.strip()}」"
        return f"coord({self.x}, {self.y})"


class ObservationSnapshot(BaseModel):
    media_id: str
    image_path: str
    width: int
    height: int
    captured_at: str = Field(default_factory=utc_now_iso)
    foreground_package: str | None = None
    foreground_activity: str | None = None
    display_id: str | None = None
    frame_sha256: str


class TaskState(BaseModel):
    """Lightweight optional scratchpad & handoff state (never enforces mandatory step ticking)."""

    session_id: str
    goal: str = ""
    notes: list[str] = Field(default_factory=list)
    plan: list[str] = Field(default_factory=list)
    status: Literal["active", "waiting_human", "completed", "failed"] = "active"
    updated_at: str = Field(default_factory=utc_now_iso)


EnvelopeStatus = Literal[
    "ok",
    "not_found",
    "ambiguous",
    "not_implemented",
    "need_human",
    "blocked",
    "checkpoint",
    "escalate",
    "error",
]


class ResultEnvelope(BaseModel):
    """Unified return structure for every Toco tool."""

    ok: bool
    status: EnvelopeStatus
    run_id: str
    tool: str
    summary: str
    error_code: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    screenshot_id: str | None = None
    screenshot_path: str | None = None
    duration_ms: float = 0.0
