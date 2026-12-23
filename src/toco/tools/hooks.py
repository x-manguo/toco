"""Reserved optional pre-tap screen-change check hook.

Per M0 architectural decision: disabled by default (NoopPreTapCheck) so live streams,
videos, and animated UIs never trigger false positives. Tools NEVER silently dismiss popups.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from PIL import Image


@dataclass(slots=True)
class PreTapCheckResult:
    allow_tap: bool = True
    reason: str = "pre_tap_check_disabled_in_m0"
    details: dict[str, Any] = field(default_factory=dict)


class PreTapCheck(Protocol):
    """Extension hook invoked optionally between localization and physical tap."""

    name: str

    def check(
        self,
        *,
        before_image: Image.Image,
        latest_image: Image.Image | None,
        point_px: tuple[int, int],
        instruction: str,
    ) -> PreTapCheckResult: ...


class NoopPreTapCheck:
    """Default M0 no-op hook: reserves the extension boundary without blocking clicks."""

    name = "noop"

    def check(
        self,
        *,
        before_image: Image.Image,
        latest_image: Image.Image | None,
        point_px: tuple[int, int],
        instruction: str,
    ) -> PreTapCheckResult:
        return PreTapCheckResult(allow_tap=True, reason="disabled_in_m0")
