"""DeviceDriver abstract contract and crash-safe cross-process DeviceGate."""
from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Iterator

from PIL import Image

from toco.core.types import (
    DeviceBusyError,
    DeviceCapability,
    DeviceIdentity,
    NotImplementedStrategyError,
)


class DeviceDriver(ABC):
    """Hardware Abstraction Layer (HAL).

    Upper layers (tools, runtime, MCP) ONLY talk to this interface.
    All ADB commands are strictly confined to `toco.devices.adb`.
    """

    @abstractmethod
    def identity(self) -> DeviceIdentity:
        """Return bound device metadata and native internal screen dimensions."""

    def capabilities(self) -> set[DeviceCapability]:
        return set(self.identity().capabilities)

    @abstractmethod
    def screenshot(self) -> Image.Image:
        """Capture a validated RGB screenshot from the bound physical display."""

    @abstractmethod
    def foreground_app(self) -> dict[str, str | None]:
        """Return {'package': ..., 'activity': ..., 'window': ...} of current focus."""

    @abstractmethod
    def tap(self, x_px: int, y_px: int) -> None:
        """Send a single tap at physical pixel coordinates."""

    def double_tap(self, x_px: int, y_px: int, *, interval_ms: int = 80) -> None:
        """Send a double-tap at physical pixel coordinates (default: two rapid taps)."""
        self.tap(x_px, y_px)
        gap_s = max(0.02, min(0.25, float(interval_ms) / 1000.0))
        time.sleep(gap_s)
        self.tap(x_px, y_px)

    @abstractmethod
    def long_press(self, x_px: int, y_px: int, duration_ms: int = 800) -> None:
        """Send a long press at physical pixel coordinates."""

    @abstractmethod
    def swipe(self, x1_px: int, y1_px: int, x2_px: int, y2_px: int, duration_ms: int = 350) -> None:
        """Send a swipe gesture between two physical pixel coordinates."""

    def drag(
        self,
        x1_px: int,
        y1_px: int,
        x2_px: int,
        y2_px: int,
        *,
        hold_ms: int = 0,
        duration_ms: int = 450,
    ) -> None:
        """One-shot discrete drag from (x1, y1) to (x2, y2) with optional initial hold."""
        if hold_ms <= 0:
            self.swipe(x1_px, y1_px, x2_px, y2_px, duration_ms=duration_ms)
            return
        try:
            tid = self.touch_down(x1_px, y1_px)
            try:
                time.sleep(max(0.05, float(hold_ms) / 1000.0))
                steps = max(4, min(20, int(round(duration_ms / 35.0))))
                step_delay = max(12, int(round(duration_ms / float(steps))))
                self.touch_move(tid, x2_px, y2_px, steps=steps, step_delay_ms=step_delay)
            finally:
                self.touch_up(tid)
        except NotImplementedStrategyError:
            self.swipe(x1_px, y1_px, x2_px, y2_px, duration_ms=max(duration_ms, hold_ms + duration_ms))

    def pinch(
        self,
        x_px: int,
        y_px: int,
        *,
        action: str = "zoom_in",
        scale: float = 1.0,
        duration_ms: int | None = None,
    ) -> None:
        """Two-finger pinch zoom (`zoom_in` spreads fingers apart; `zoom_out` pinches inward)."""
        raise NotImplementedStrategyError(
            "Two-finger `pinch` requires a multi-touch hardware HID driver (not supported under pure ADB)."
        )

    @abstractmethod
    def press_key(self, key: str) -> None:
        """Send a logical key event (e.g. 'back', 'home', 'enter', 'recent', 'delete')."""

    @abstractmethod
    def paste(self) -> None:
        """Trigger paste (Ctrl+V / KEYCODE_PASTE) into the currently focused input."""

    @abstractmethod
    def select_all_and_delete(self) -> None:
        """Select all text in the currently focused input and delete it."""

    @abstractmethod
    def set_clipboard(self, text: str) -> dict[str, Any]:
        """Write UTF-8 text to device clipboard and await verified ACK."""

    def clear_clipboard(self) -> dict[str, Any]:
        """Clear clipboard by writing empty text."""
        return self.set_clipboard("")

    def is_ime_visible(self) -> bool | None:
        """Return True/False if soft keyboard visibility can be queried, else None."""
        return None

    def bridge_health(self) -> dict[str, Any]:
        return {"ok": False, "error": "bridge_not_configured"}

    def ensure_bridge_ready(
        self,
        *,
        return_to_previous: bool = True,
        wait_timeout_s: float = 4.0,
    ) -> dict[str, Any]:
        """Optional hook to wake/start the LAN clipboard bridge before focusing an input field."""
        bh = self.bridge_health()
        return {"ok": bool(bh.get("ok")), "restarted": False, "health": bh}

    def start_bridge(
        self,
        *,
        return_to_previous: bool = True,
        wait_timeout_s: float = 5.0,
    ) -> dict[str, Any]:
        raise NotImplementedStrategyError("Driver does not support automated bridge startup.")

    def stop_bridge(self) -> None:
        raise NotImplementedStrategyError("Driver does not support automated bridge stop.")

    def sync_bridge_token(self, dest_path: Path) -> Path:
        raise NotImplementedStrategyError("Driver does not support bridge token sync.")

    @abstractmethod
    def check_health(self) -> dict[str, Any]:
        """Run non-destructive health checks on device link & clipboard bridge."""

    # --- M1 Streaming Touch Interface (touch_down / touch_move / touch_up) ---

    def active_touch(self) -> dict[str, Any] | None:
        """Return currently held touch state, or None if no finger is down."""
        return None

    def touch_down(self, x_px: int, y_px: int, *, ttl_ms: int = 60000) -> str:
        raise NotImplementedStrategyError(
            "Streaming touch (`touch_down`) is not supported by this device driver."
        )

    def touch_move(
        self,
        touch_id: str,
        x_px: int,
        y_px: int,
        *,
        steps: int = 3,
        step_delay_ms: int = 25,
    ) -> None:
        raise NotImplementedStrategyError(
            "Streaming touch (`touch_move`) is not supported by this device driver."
        )

    def touch_move_path(
        self,
        touch_id: str,
        points_px: list[tuple[int, int]],
        *,
        steps_per_segment: int = 4,
        step_delay_ms: int = 22,
    ) -> None:
        """Slide an active held finger smoothly across multiple consecutive turning points."""
        for px, py in points_px:
            self.touch_move(touch_id, px, py, steps=steps_per_segment, step_delay_ms=step_delay_ms)

    def touch_up(self, touch_id: str | None = None, *, cancel: bool = False) -> dict[str, Any]:
        raise NotImplementedStrategyError(
            "Streaming touch (`touch_up`) is not supported by this device driver."
        )

    def start_screen_recording(
        self,
        *,
        bit_rate: int = 6_000_000,
        time_limit_s: int = 180,
        show_touches: bool = True,
    ) -> dict[str, Any]:
        raise NotImplementedStrategyError("Screen recording is not supported by this device driver.")

    def stop_screen_recording(self, output_path: Path) -> dict[str, Any]:
        raise NotImplementedStrategyError("Screen recording is not supported by this device driver.")


class DeviceGate:
    """Single-writer cross-process + in-process lock protecting physical device actions.

    Uses POSIX `fcntl.flock` so the OS kernel guarantees automatic lock release if a holder
    process crashes (preventing zombie PID lockouts), plus an in-process RLock for threads.
    """

    def __init__(self, lock_path: Path, default_timeout_s: float = 30.0):
        self.lock_path = Path(lock_path)
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.default_timeout_s = max(0.1, float(default_timeout_s))
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._fd: int | None = None

    @contextmanager
    def acquire(self, *, reason: str = "device_op", timeout_s: float | None = None) -> Iterator[None]:
        deadline = time.monotonic() + (self.default_timeout_s if timeout_s is None else max(0.05, float(timeout_s)))

        acquired_thread = self._thread_lock.acquire(timeout=max(0.05, deadline - time.monotonic()))
        if not acquired_thread:
            raise DeviceBusyError(f"Timed out waiting for in-process DeviceGate lock ({reason})")

        try:
            if self._depth > 0:
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                return

            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            locked = False
            try:
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            holder = self._read_holder_info()
                            raise DeviceBusyError(
                                f"DeviceGate is held by another process ({holder}) while attempting {reason}"
                            )
                        time.sleep(0.02)

                meta = {
                    "pid": os.getpid(),
                    "reason": reason,
                    "acquired_at": datetime.now(timezone.utc).isoformat(),
                }
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, (json.dumps(meta, ensure_ascii=False) + "\n").encode("utf-8"))
                self._fd = fd
                self._depth = 1
                yield
            finally:
                self._depth = 0
                self._fd = None
                if locked:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    os.close(fd)
                except OSError:
                    pass
        finally:
            self._thread_lock.release()

    def _read_holder_info(self) -> str:
        try:
            txt = self.lock_path.read_text(encoding="utf-8").strip()
            return txt or "unknown_holder"
        except OSError:
            return "unknown_holder"
