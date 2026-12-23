"""HardwareDriver implementing Toco DeviceDriver HAL (zero-ADB ESP32-S3 + MS2130 UVC)."""
from __future__ import annotations

import atexit
from dataclasses import asdict
from pathlib import Path
import random
import shutil
import tempfile
import threading
import time
from typing import Any
import uuid

from PIL import Image

from toco.core.types import (
    DeviceBusyError,
    DeviceCapability,
    DeviceError,
    DeviceIdentity,
    NotImplementedStrategyError,
)
from toco.devices.bridge import ClipboardBridgeClient
from toco.devices.base import DeviceDriver
from .calibration import CalibrationProfile, CoordinateMapper
from .esp32_link import Esp32Link
from .kinematics import KinematicsEngine
from .protocol import BleOp, BleState, PlayerState, TouchEndMode, UsbAction
from .uvc_capture import UvcFrameGrabber


class HardwareDriver(DeviceDriver):
    """Zero-ADB physical hardware driver: ESP32-S3 (USB HID Touch + BLE HID Keyboard) + MS2130 UVC capture."""

    def __init__(
        self,
        *,
        esp32_port: str | None = None,
        uvc_device_index: int | None = None,
        profile: CalibrationProfile | None = None,
        bridge_endpoint: str | None = None,
        bridge_token: str | None = None,
        device_model: str = "Pixel_8a",
        allow_ble_keyboard: bool = False,
    ) -> None:
        self.profile = profile or CalibrationProfile.for_pixel8a_external()
        self.mapper = CoordinateMapper(self.profile)
        self.kin = KinematicsEngine(
            hid_span_x=self.profile.hid_x_max - self.profile.hid_x_min,
            hid_span_y=self.profile.hid_y_max - self.profile.hid_y_min,
        )
        self.link = Esp32Link(port=esp32_port)
        self.grabber = UvcFrameGrabber(device_index=uvc_device_index, profile=self.profile)
        self.bridge_endpoint = bridge_endpoint.rstrip("/") if bridge_endpoint else None
        self.bridge_token = bridge_token
        self._bridge = (
            ClipboardBridgeClient(self.bridge_endpoint, self.bridge_token)
            if self.bridge_endpoint
            else None
        )
        self.device_model = device_model
        self.allow_ble_keyboard = bool(allow_ble_keyboard)

        self._opened = False
        self._touch_lock = threading.Lock()
        self._active_touch: dict[str, Any] | None = None
        self._identity_cache: DeviceIdentity | None = None
        atexit.register(self._safe_atexit_close)

    def _safe_atexit_close(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def open(self) -> None:
        if self._opened:
            return
        self.link.open()
        self.grabber.start()
        self._opened = True

    def close(self) -> None:
        if not self._opened:
            return
        try:
            if self._active_touch is not None:
                self.link.abort()
                self._active_touch = None
        finally:
            self.grabber.stop()
            self.link.close()
            self._opened = False

    def _ensure_open(self) -> None:
        if not self._opened:
            self.open()

    def _ensure_ble_ready(self) -> None:
        if not self.allow_ble_keyboard:
            raise NotImplementedStrategyError(
                "BLE keyboard is disabled by default (pure-touch mode). "
                "Use `pure_touch_clipboard_chip` / on-screen touch gestures, or enable TOCO_ALLOW_BLE_KEYBOARD=1."
            )
        st = self.link.status()
        if st.ble_state in (BleState.CONNECTED, BleState.ENCRYPTED):
            return
        self.link.ble_ctrl(BleOp.CONNECT)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            st = self.link.status()
            if st.ble_state in (BleState.CONNECTED, BleState.ENCRYPTED):
                return
            time.sleep(0.15)
        raise DeviceError(f"BLE keyboard is not connected (state={st.ble_state.name}); pair 'Toco HID Keyboard' first")

    def identity(self) -> DeviceIdentity:
        self._ensure_open()
        if self._identity_cache is None:
            hello = self.link.hello()
            caps = [
                DeviceCapability.SCREENSHOT,
                DeviceCapability.TAP,
                DeviceCapability.LONG_PRESS,
                DeviceCapability.SWIPE,
                DeviceCapability.PRESS_KEY,
                DeviceCapability.STREAM_TOUCH,
            ]
            if self.allow_ble_keyboard:
                caps.append(DeviceCapability.PASTE)
            if self.bridge_endpoint:
                caps.append(DeviceCapability.CLIPBOARD_BRIDGE)
            self._identity_cache = DeviceIdentity(
                driver="hardware",
                serial=f"esp32:{self.link.port}",
                model=self.device_model,
                manufacturer=hello.persona_id,
                android_version="",
                logical_display_id="uvc",
                physical_display_id=f"hdmi:{self.profile.hdmi_width}x{self.profile.hdmi_height}",
                screen_width=self.profile.crop_x1 - self.profile.crop_x0,
                screen_height=self.profile.crop_y1 - self.profile.crop_y0,
                capabilities=caps,
            )
        return self._identity_cache

    def screenshot(self) -> Image.Image:
        self._ensure_open()
        return self.grabber.grab_image(crop_content=True, wait_fresh=True)

    def foreground_app(self) -> dict[str, str | None]:
        # Zero-ADB physical mode has no OS telemetry; upper visual layers tolerate None gracefully
        return {"package": None, "activity": None, "window": None}

    def _screen_px_to_hid(self, x_px: int, y_px: int) -> tuple[int, int]:
        crop_w = max(2, self.profile.crop_x1 - self.profile.crop_x0)
        crop_h = max(2, self.profile.crop_y1 - self.profile.crop_y0)
        u = max(0.0, min(1.0, float(x_px) / float(crop_w - 1)))
        v = max(0.0, min(1.0, float(y_px) / float(crop_h - 1)))
        return self.mapper.norm_to_hid(u * 1000.0, v * 1000.0)

    def tap(self, x_px: int, y_px: int) -> None:
        self._ensure_open()
        hx, hy = self._screen_px_to_hid(x_px, y_px)
        frames = self.kin.build_tap(hx, hy)
        self.link.play_touch_frames(frames, end_mode=TouchEndMode.RELEASE)

    def long_press(self, x_px: int, y_px: int, duration_ms: int = 800) -> None:
        self._ensure_open()
        hx, hy = self._screen_px_to_hid(x_px, y_px)
        frames = self.kin.build_long_press(hx, hy, duration_ms=duration_ms)
        self.link.play_touch_frames(frames, end_mode=TouchEndMode.RELEASE)

    def swipe(self, x1_px: int, y1_px: int, x2_px: int, y2_px: int, duration_ms: int = 420) -> None:
        self._ensure_open()
        hx1, hy1 = self._screen_px_to_hid(x1_px, y1_px)
        hx2, hy2 = self._screen_px_to_hid(x2_px, y2_px)
        # Default to controlled braked slow_drag so lists stop cleanly without inertial fling overshoot
        eff_dur = max(380, int(duration_ms)) if duration_ms >= 220 else int(duration_ms)
        sp = "fast_fling" if duration_ms < 220 else "slow_drag"
        frames = self.kin.build_swipe(hx1, hy1, hx2, hy2, duration_ms=eff_dur, speed_profile=sp)
        self.link.play_touch_frames(frames, end_mode=TouchEndMode.RELEASE)

    def pinch(
        self,
        x_px: int,
        y_px: int,
        *,
        action: str = "zoom_in",
        scale: float = 1.0,
        duration_ms: int | None = None,
    ) -> None:
        """Native 2-finger HID multitouch zoom (`zoom_in` -> pinch_out, `zoom_out` -> pinch_in)."""
        self._ensure_open()
        act = str(action or "zoom_in").strip().lower()
        if act not in ("zoom_in", "zoom_out", "out", "in"):
            raise ValueError(f"Unsupported pinch action: {action!r}; use 'zoom_in' or 'zoom_out'.")
        hid_dir = "pinch_out" if act in ("zoom_in", "out") else "pinch_in"
        hx, hy = self._screen_px_to_hid(x_px, y_px)
        frames = self.kin.build_pinch(
            hx,
            hy,
            direction=hid_dir,  # type: ignore[arg-type]
            span_scale=max(0.25, min(2.0, float(scale))),
            duration_ms=duration_ms,
        )
        self.link.play_touch_frames(frames, end_mode=TouchEndMode.RELEASE)

    def _tap_nav_button(self, target_norm: tuple[float, float]) -> None:
        jitter = max(0.0, float(self.profile.nav_tap_jitter_norm))
        nx = target_norm[0] + random.uniform(-jitter, jitter)
        ny = target_norm[1] + random.uniform(-jitter, jitter)
        hx, hy = self.mapper.norm_to_hid(nx, ny)
        frames = self.kin.build_tap(hx, hy, style="quick")
        self.link.play_touch_frames(frames, end_mode=TouchEndMode.RELEASE)

    def press_key(self, key: str) -> None:
        self._ensure_open()
        k = key.strip().lower()
        if not self.allow_ble_keyboard:
            if k == "home":
                self._tap_nav_button(self.profile.nav_home_norm)
                return
            if k in ("back", "escape", "esc"):
                self._tap_nav_button(self.profile.nav_back_norm)
                return
            if k in ("recent", "recents", "app_switch", "overview"):
                self._tap_nav_button(self.profile.nav_recent_norm)
                return
            if k in ("wake", "wakeup", "system_wake_up"):
                self.wake_screen(auto_disconnect_ble=True)
                return
            if k in ("sleep", "lock", "system_sleep"):
                self.sleep_screen()
                return
        self._ensure_ble_ready()
        evs = self.kin.build_single_key(key)
        self.link.send_key_seq(evs)

    def wake_screen(
        self,
        *,
        prefer_usb: bool = True,
        allow_ble_fallback: bool = True,
        auto_disconnect_ble: bool = True,
        connect_timeout_s: float = 4.0,
    ) -> dict[str, Any]:
        """Idempotent screen wake via HID System Control 0x83 (KEY_WAKEUP -> KEYCODE_WAKEUP).

        By default uses USB OTG Remote Wakeup + Report ID 3 (System Control 0x83, Array 0x03) directly
        over the touchscreen interface with zero BLE involvement. Optionally falls back to BLE HID
        0x83 if USB wake fails and `allow_ble_fallback=True`.
        """
        self._ensure_open()
        usb_err: str | None = None
        if prefer_usb:
            try:
                res = self.link.usb_wake()
                if res.ok:
                    return {
                        "ok": True,
                        "transport": "usb_hid",
                        "usage": "0x83 (System Wake Up)",
                        "elapsed_ms": res.elapsed_ms,
                        "was_suspended": res.was_suspended,
                        "remote_wakeup_en": res.remote_wakeup_en,
                        "resume_sent": res.resume_sent,
                        "resumed_ok": res.resumed_ok,
                        "press_ok": res.press_ok,
                        "release_ok": res.release_ok,
                    }
                usb_err = f"usb_wake rc={res.rc.name} (was_suspended={res.was_suspended}, rwu={res.remote_wakeup_en})"
            except Exception as exc:
                usb_err = f"{type(exc).__name__}: {exc}"
            if not allow_ble_fallback:
                raise DeviceError(f"USB HID wake_screen failed: {usb_err}")

        st0 = self.link.status()
        was_connected = st0.ble_state in (BleState.CONNECTED, BleState.ENCRYPTED)
        if not was_connected:
            self.link.ble_ctrl(BleOp.CONNECT)
            deadline = time.monotonic() + float(connect_timeout_s)
            while time.monotonic() < deadline:
                st = self.link.status()
                if st.ble_state in (BleState.CONNECTED, BleState.ENCRYPTED):
                    break
                time.sleep(0.15)
            else:
                raise DeviceError(
                    f"BLE HID failed to reconnect within {connect_timeout_s}s for wake_screen "
                    f"(state={st.ble_state.name}, usb_err={usb_err})"
                )
        try:
            evs = self.kin.build_single_key("system_wake_up")
            done = self.link.send_key_seq(evs)
        finally:
            if auto_disconnect_ble and not was_connected and not self.allow_ble_keyboard:
                time.sleep(0.15)
                self.link.ble_ctrl(BleOp.DISCONNECT)
        return {
            "ok": True,
            "transport": "ble_hid",
            "usage": "0x83 (System Wake Up)",
            "usb_error": usb_err,
            "was_ble_connected": was_connected,
            "auto_disconnected": bool(auto_disconnect_ble and not was_connected and not self.allow_ble_keyboard),
            "elapsed_ms": done.elapsed_ms,
        }

    def sleep_screen(self) -> dict[str, Any]:
        """Unidirectional screen sleep/lock via USB HID (Android SysCtrl 0x02 / iOS Consumer 0x019E)."""
        self._ensure_open()
        res = self.link.usb_action(UsbAction.SLEEP)
        if not res.ok:
            raise DeviceError(
                f"USB HID sleep_screen failed: rc={res.rc.name} "
                f"(was_suspended={res.was_suspended}, rwu={res.remote_wakeup_en})"
            )
        return {
            "ok": True,
            "transport": "usb_hid",
            "action": "SLEEP",
            "elapsed_ms": res.elapsed_ms,
            "press_ok": res.press_ok,
            "release_ok": res.release_ok,
        }

    def paste(self) -> None:
        self._ensure_open()
        self._ensure_ble_ready()
        self.link.send_key_seq(self.kin.build_paste())

    def select_all_and_delete(self) -> None:
        self._ensure_open()
        self._ensure_ble_ready()
        self.link.send_key_seq(self.kin.build_select_all_and_delete())

    def set_clipboard(self, text: str) -> dict[str, Any]:
        if self._bridge is None:
            raise NotImplementedStrategyError("LAN clipboard bridge is not configured for HardwareDriver")
        return self._bridge.set_clipboard(text)

    def bridge_health(self) -> dict[str, Any]:
        if self._bridge is None:
            return {"ok": False, "error": "bridge_not_configured"}
        bh = self._bridge.health()
        bh["has_token"] = self._bridge.has_token
        return bh

    def check_health(self) -> dict[str, Any]:
        bridge_info = self.bridge_health()
        try:
            self._ensure_open()
            hello = self.link.hello()
            st = self.link.status()
            t0 = time.monotonic()
            img = self.grabber.grab_image(crop_content=True, wait_fresh=True)
            grab_ms = round((time.monotonic() - t0) * 1000.0, 2)
            return {
                "ok": hello.usb_mounted and img.width > 0 and img.height > 0,
                "driver": "hardware",
                "esp32_port": self.link.port,
                "fw_version": hello.fw_version,
                "os_profile": st.os_profile.name,
                "persona_id": hello.persona_id,
                "usb_mounted": st.usb_mounted,
                "usb_suspended": st.usb_suspended,
                "remote_wakeup_en": st.remote_wakeup_en,
                "ble_state": st.ble_state.name,
                "player_state": st.player_state.name,
                "free_frames": st.free_frames,
                "uvc_size": [img.width, img.height],
                "uvc_grab_ms": grab_ms,
                "bridge": bridge_info,
            }
        except Exception as exc:
            return {
                "ok": False,
                "driver": "hardware",
                "esp32_port": self.link.port,
                "error": f"{type(exc).__name__}: {exc}",
                "bridge": bridge_info,
            }

    # --- Streaming Touch (native 200Hz ESP32 HOLD + local micro-tremor) ---

    def active_touch(self) -> dict[str, Any] | None:
        with self._touch_lock:
            if self._active_touch is None:
                return None
            cur = dict(self._active_touch)
        cur["held_ms"] = round((time.monotonic() - float(cur["started_mono"])) * 1000.0, 1)
        return cur

    def touch_down(self, x_px: int, y_px: int, *, ttl_ms: int = 15000) -> str:
        self._ensure_open()
        with self._touch_lock:
            if self._active_touch is not None:
                st = self.link.status()
                if st.player_state == PlayerState.IDLE:
                    self._active_touch = None
                else:
                    raise DeviceBusyError(
                        f"Touch stream {self._active_touch['touch_id']!r} is already active at "
                        f"({self._active_touch['x_px']}, {self._active_touch['y_px']}). Call touch_up first."
                    )
            ttl = max(1500, min(60000, int(ttl_ms)))
            hx, hy = self._screen_px_to_hid(x_px, y_px)
            frames = self.kin.build_touch_down(hx, hy)
            self.link.play_touch_frames(frames, end_mode=TouchEndMode.HOLD, ttl_ms=ttl)
            tid = f"hw-{uuid.uuid4().hex[:8]}"
            self._active_touch = {
                "touch_id": tid,
                "x_px": int(round(x_px)),
                "y_px": int(round(y_px)),
                "hid_x": hx,
                "hid_y": hy,
                "ttl_ms": ttl,
                "move_count": 0,
                "started_mono": time.monotonic(),
                "started_ts": time.time(),
            }
            return tid

    def touch_move(
        self,
        touch_id: str,
        x_px: int,
        y_px: int,
        *,
        steps: int = 3,
        step_delay_ms: int = 25,
    ) -> None:
        self.touch_move_path(touch_id, [(x_px, y_px)], steps_per_segment=steps, step_delay_ms=step_delay_ms)

    def touch_move_path(
        self,
        touch_id: str,
        points_px: list[tuple[int, int]],
        *,
        steps_per_segment: int = 4,
        step_delay_ms: int = 22,
    ) -> None:
        self._ensure_open()
        if not points_px:
            return
        with self._touch_lock:
            if self._active_touch is None or self._active_touch["touch_id"] != touch_id:
                raise DeviceError(f"No active hardware touch matching {touch_id!r}")
            start_hid = (int(self._active_touch["hid_x"]), int(self._active_touch["hid_y"]))
            wps_hid = [self._screen_px_to_hid(px, py) for px, py in points_px]
            ms_per_seg = max(60, int(steps_per_segment) * int(step_delay_ms))
            frames = self.kin.build_touch_move_path(start_hid, wps_hid, ms_per_segment=ms_per_seg)
            self.link.play_touch_frames(
                frames,
                end_mode=TouchEndMode.HOLD,
                ttl_ms=int(self._active_touch["ttl_ms"]),
            )
            self._active_touch["x_px"], self._active_touch["y_px"] = int(round(points_px[-1][0])), int(round(points_px[-1][1]))
            self._active_touch["hid_x"], self._active_touch["hid_y"] = wps_hid[-1]
            self._active_touch["move_count"] = int(self._active_touch["move_count"]) + len(points_px)

    def touch_up(self, touch_id: str | None = None, *, cancel: bool = False) -> dict[str, Any]:
        self._ensure_open()
        with self._touch_lock:
            if self._active_touch is None:
                raise DeviceError("No active touch stream to release")
            if touch_id is not None and self._active_touch["touch_id"] != touch_id:
                raise DeviceError(f"Active touch mismatch: expected {self._active_touch['touch_id']}, got {touch_id}")
            cur = self._active_touch
            self._active_touch = None
        held_ms = round((time.monotonic() - float(cur["started_mono"])) * 1000.0, 1)
        if cancel:
            done = self.link.abort()
            return {
                "ok": True,
                "touch_id": cur["touch_id"],
                "action": "CANCEL",
                "cancelled": True,
                "x_px": cur["x_px"],
                "y_px": cur["y_px"],
                "move_count": int(cur["move_count"]),
                "held_ms": held_ms,
                "done": asdict(done),
            }
        frames = self.kin.build_touch_up(int(cur["hid_x"]), int(cur["hid_y"]))
        done = self.link.play_touch_frames(frames, end_mode=TouchEndMode.RELEASE)
        return {
            "ok": True,
            "touch_id": cur["touch_id"],
            "action": "UP",
            "cancelled": False,
            "x_px": cur["x_px"],
            "y_px": cur["y_px"],
            "move_count": int(cur["move_count"]),
            "held_ms": held_ms,
            "done": asdict(done),
        }

    def start_screen_recording(
        self,
        *,
        bit_rate: int = 6_000_000,
        time_limit_s: int = 180,
        show_touches: bool = True,
    ) -> dict[str, Any]:
        self._ensure_open()
        tmp_path = Path(tempfile.gettempdir()) / f"toco_uvc_rec_{int(time.time())}_{uuid.uuid4().hex[:8]}.mp4"
        return self.grabber.start_recording(tmp_path)

    def stop_screen_recording(self, output_path: Path) -> dict[str, Any]:
        res = self.grabber.stop_recording()
        src = Path(str(res["path"])) if res.get("path") else None
        if src and src.is_file():
            output_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(output_path))
            res["path"] = str(output_path)
        return res
