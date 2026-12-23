"""ADB DeviceDriver with explicit Pixel serial binding and internal display lock.

THIS IS THE ONLY MODULE IN TOCO ALLOWED TO INVOKE `adb`.
"""
from __future__ import annotations

import atexit
from dataclasses import dataclass
import io
import os
from pathlib import Path
import re
import shlex
import subprocess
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
    DeviceNotFoundError,
    TocoValidationError,
)
from toco.devices.base import DeviceDriver
from toco.devices.bridge import ClipboardBridgeClient

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

KEYCODE_MAP: dict[str, int] = {
    "home": 3,
    "back": 4,
    "tab": 61,
    "space": 62,
    "enter": 66,
    "delete": 67,
    "backspace": 67,
    "escape": 111,
    "esc": 111,
    "recent": 187,
    "app_switch": 187,
    "overview": 187,
    "volume_up": 24,
    "volume_down": 25,
    "power": 26,
    "paste": 279,
    "copy": 278,
    "cut": 277,
    "dpad_up": 19,
    "dpad_down": 20,
    "dpad_left": 21,
    "dpad_right": 22,
}


def list_adb_devices(*, timeout_s: float = 10.0) -> list[dict[str, str]]:
    """Parse `adb devices -l` into structured device descriptors."""
    try:
        proc = subprocess.run(
            ["adb", "devices", "-l"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except FileNotFoundError as exc:
        raise DeviceError("`adb` binary not found in PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise DeviceError("`adb devices -l` timed out") from exc

    if proc.returncode != 0:
        raise DeviceError(f"`adb devices -l` failed: {proc.stderr.strip()[:400]}")

    devices: list[dict[str, str]] = []
    for raw in proc.stdout.splitlines()[1:]:
        line = raw.strip()
        if not line:
            continue
        # Handle `(no serial number)   device usb:...` cleanly
        if line.startswith("(no serial number)"):
            rest = line[len("(no serial number)") :].strip().split()
            serial = "(no serial number)"
            state = rest[0] if rest else "unknown"
            kvs = rest[1:]
        else:
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            kvs = parts[2:]
        entry: dict[str, str] = {"serial": serial, "state": state}
        for tok in kvs:
            if ":" in tok:
                k, v = tok.split(":", 1)
                entry[k] = v
        devices.append(entry)
    return devices


def discover_adb_serial(
    *,
    preferred_serial: str | None = None,
    preferred_model: str = "Pixel_8a",
) -> str:
    """Resolve an explicit online ADB serial; never falls back to implicit unscoped `adb`."""
    devices = list_adb_devices()
    online = [d for d in devices if d.get("state") == "device" and d.get("serial") != "(no serial number)"]

    if preferred_serial:
        for d in online:
            if d["serial"] == preferred_serial:
                return d["serial"]
        available = [f"{d['serial']} (model={d.get('model', '?')}, state={d.get('state')})" for d in devices]
        raise DeviceNotFoundError(
            f"Preferred ADB serial {preferred_serial!r} is not online. Available: {available}"
        )

    norm_target = preferred_model.replace(" ", "_").lower()
    matched = [
        d for d in online if (d.get("model", "").replace(" ", "_").lower() == norm_target)
    ]
    if len(matched) == 1:
        return matched[0]["serial"]
    if len(matched) > 1:
        # Prefer wireless TLS or USB consistently only if caller disambiguates via TOCO_ADB_SERIAL
        serials = [d["serial"] for d in matched]
        raise DeviceNotFoundError(
            f"Multiple devices matched model {preferred_model!r}: {serials}. Set TOCO_ADB_SERIAL explicitly."
        )

    if len(online) == 1:
        return online[0]["serial"]

    available = [f"{d['serial']} (model={d.get('model', '?')}, state={d.get('state')})" for d in devices]
    raise DeviceNotFoundError(
        f"Could not uniquely discover ADB device for model={preferred_model!r}. "
        f"Set TOCO_ADB_SERIAL explicitly. Available: {available}"
    )


@dataclass
class _ActiveAdbTouch:
    touch_id: str
    x_px: int
    y_px: int
    screen_x_px: int
    screen_y_px: int
    started_at: float
    last_move_at: float
    ttl_ms: int
    move_count: int = 0
    timer: threading.Timer | None = None


class AdbDriver(DeviceDriver):
    """Production ADB driver locked to a single serial and internal display."""

    def __init__(
        self,
        *,
        serial: str | None = None,
        preferred_model: str = "Pixel_8a",
        bridge: ClipboardBridgeClient | None = None,
        command_timeout_s: float = 20.0,
        uvc_device_index: int | None = None,
        uvc_calib_file: Path | None = None,
    ):
        self._preferred_serial = serial
        self._preferred_model = preferred_model
        self._bridge = bridge
        self._command_timeout_s = float(command_timeout_s)
        self._uvc_device_index = uvc_device_index
        self._uvc_calib_file = uvc_calib_file
        self._uvc_profile: Any | None = None
        self._uvc: Any | None = None
        self._uvc_lock = threading.Lock()
        self._phys_w: int = 1080
        self._phys_h: int = 2400
        self._identity: DeviceIdentity | None = None
        self._serial: str | None = None
        self._touch_lock = threading.RLock()
        self._active_touch: _ActiveAdbTouch | None = None
        self._active_recording: dict[str, Any] | None = None
        atexit.register(self._atexit_cleanup)

    def connect(self) -> DeviceIdentity:
        """Bind serial and internal physical/logical display IDs."""
        if self._identity is not None:
            return self._identity

        serial = discover_adb_serial(
            preferred_serial=self._preferred_serial,
            preferred_model=self._preferred_model,
        )
        self._serial = serial

        model = self._shell("getprop", "ro.product.model")
        manufacturer = self._shell("getprop", "ro.product.manufacturer")
        android_ver = self._shell("getprop", "ro.build.version.release")

        displays = self._shell("dumpsys", "display")
        internal = re.search(
            r"DisplayViewport\{type=INTERNAL,.*?displayId=(\d+), uniqueId='local:(\d+)'.*?"
            r"logicalFrame=Rect\(0, 0 - (\d+), (\d+)\)",
            displays,
        )
        if not internal:
            # Fallback to wm size + display 0 if ROM formats DisplayViewport differently
            wm_out = self._shell("wm", "size")
            m_size = re.search(r"(\d+)x(\d+)", wm_out)
            if not m_size:
                raise DeviceError(f"Cannot establish internal display identity on {serial}")
            logical_id = "0"
            physical_id = ""
            w, h = int(m_size.group(1)), int(m_size.group(2))
        else:
            logical_id, physical_id, w_s, h_s = internal.groups()
            w, h = int(w_s), int(h_s)

        self._phys_w, self._phys_h = w, h
        screen_w, screen_h = w, h
        if self._uvc_device_index is not None:
            prof = self._load_uvc_profile()
            screen_w = max(1, int(prof.crop_x1) - int(prof.crop_x0))
            screen_h = max(1, int(prof.crop_y1) - int(prof.crop_y0))

        caps = [
            DeviceCapability.SCREENSHOT,
            DeviceCapability.TAP,
            DeviceCapability.LONG_PRESS,
            DeviceCapability.SWIPE,
            DeviceCapability.PRESS_KEY,
            DeviceCapability.PASTE,
            DeviceCapability.FOREGROUND_APP,
            DeviceCapability.STREAM_TOUCH,
        ]
        if self._bridge is not None:
            caps.append(DeviceCapability.CLIPBOARD_BRIDGE)

        self._identity = DeviceIdentity(
            driver="adb",
            serial=serial,
            model=model,
            manufacturer=manufacturer,
            android_version=android_ver,
            logical_display_id=logical_id,
            physical_display_id=physical_id,
            screen_width=screen_w,
            screen_height=screen_h,
            capabilities=caps,
        )
        return self._identity

    def _load_uvc_profile(self) -> Any:
        if self._uvc_profile is None:
            from toco.devices.hardware.calibration import CalibrationProfile

            if self._uvc_calib_file and Path(self._uvc_calib_file).is_file():
                self._uvc_profile = CalibrationProfile.load(Path(self._uvc_calib_file))
            else:
                self._uvc_profile = CalibrationProfile.for_pixel8a_external()
        return self._uvc_profile

    def _ensure_uvc(self) -> Any:
        with self._uvc_lock:
            if self._uvc is None:
                from toco.devices.hardware.uvc_capture import UvcFrameGrabber

                prof = self._load_uvc_profile()
                grabber = UvcFrameGrabber(
                    device_index=self._uvc_device_index,
                    profile=prof,
                )
                grabber.start()
                self._uvc = grabber
            return self._uvc

    def _to_adb_px(self, x_px: float, y_px: float) -> tuple[int, int]:
        """Map screenshot-space pixel coords (e.g. 486x1080 UVC crop) into ADB physical touch space (1080x2400)."""
        if self._uvc_device_index is None:
            return int(round(x_px)), int(round(y_px))
        ident = self.connect()
        sx = self._phys_w / float(max(1, ident.screen_width))
        sy = self._phys_h / float(max(1, ident.screen_height))
        ax = max(0, min(self._phys_w - 1, int(round(float(x_px) * sx))))
        ay = max(0, min(self._phys_h - 1, int(round(float(y_px) * sy))))
        return ax, ay

    def close(self) -> None:
        with self._uvc_lock:
            if self._uvc is not None:
                try:
                    self._uvc.stop()
                except Exception:
                    pass
                self._uvc = None

    def identity(self) -> DeviceIdentity:
        return self.connect()

    def _adb(self, *args: object, timeout_s: float | None = None) -> bytes:
        if not self._serial:
            raise DeviceError("AdbDriver is not connected")
        t = self._command_timeout_s if timeout_s is None else float(timeout_s)
        transient_tokens = (
            "not found",
            "offline",
            "closed",
            "protocol fault",
            "connection reset",
            "broken pipe",
            "cannot connect",
        )
        retry_delays = (0.4, 0.8)
        last_err = ""
        for attempt in range(len(retry_delays) + 1):
            try:
                proc = subprocess.run(
                    ["adb", "-s", self._serial, *(str(a) for a in args)],
                    capture_output=True,
                    timeout=t,
                )
            except subprocess.TimeoutExpired as exc:
                raise DeviceError(f"ADB command timed out after {t}s: {args[0]}") from exc
            if proc.returncode == 0:
                return proc.stdout
            err = proc.stderr.decode(errors="replace").strip()[:600]
            last_err = err
            low = err.lower()
            is_transient = any(tok in low for tok in transient_tokens) and "unauthorized" not in low
            if is_transient and attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])
                continue
            raise DeviceError(f"ADB {args[0]} failed (rc={proc.returncode}): {err}")
        raise DeviceError(f"ADB {args[0]} failed: {last_err}")

    def _shell(self, *args: object, timeout_s: float | None = None) -> str:
        cmd = " ".join(shlex.quote(str(a)) for a in args)
        return self._adb("shell", cmd, timeout_s=timeout_s).decode(errors="replace").strip()

    def screenshot(self) -> Image.Image:
        ident = self.connect()
        if self._uvc_device_index is not None:
            grabber = self._ensure_uvc()
            return grabber.grab_image(crop_content=True, wait_fresh=True)

        if ident.physical_display_id:
            blob = self._adb("exec-out", "screencap", "-d", ident.physical_display_id, "-p")
        else:
            blob = self._adb("exec-out", "screencap", "-p")

        offset = blob.find(PNG_MAGIC)
        if offset < 0:
            raise DeviceError("screencap did not return valid PNG data")

        try:
            image = Image.open(io.BytesIO(blob[offset:])).convert("RGB")
            image.load()
        except Exception as exc:
            raise DeviceError(f"Failed to decode screencap PNG: {exc}") from exc

        w, h = image.size
        valid_sizes = {
            (ident.screen_width, ident.screen_height),
            (ident.screen_height, ident.screen_width),
        }
        if w < 100 or h < 100 or (w, h) not in valid_sizes:
            raise DeviceError(
                f"Invalid screenshot size {image.size}; expected one of {sorted(valid_sizes)}"
            )
        return image

    def foreground_app(self) -> dict[str, str | None]:
        ident = self.connect()
        text = self._shell("dumpsys", "window")
        windows = re.findall(r"mCurrentFocus=(Window\{[^\n]+)", text)
        activities = re.findall(r"mFocusedApp=(ActivityRecord\{[^\n]+)", text)
        win = windows[-1] if windows else None
        act = activities[-1] if activities else None

        pkg: str | None = None
        act_name: str | None = None
        for src in (win, act):
            if not src:
                continue
            m = re.search(r"([a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)+)/([a-zA-Z0-9_.$]+)", src)
            if m:
                pkg = m.group(1)
                act_name = m.group(2)
                break
        return {
            "package": pkg,
            "activity": act_name,
            "window": win,
            "display_id": ident.logical_display_id,
        }

    def tap(self, x_px: int, y_px: int) -> None:
        ident = self.connect()
        ax, ay = self._to_adb_px(x_px, y_px)
        self._shell("input", "-d", ident.logical_display_id, "tap", ax, ay)

    def double_tap(self, x_px: int, y_px: int, *, interval_ms: int = 80) -> None:
        ident = self.connect()
        x, y = self._to_adb_px(x_px, y_px)
        disp = ident.logical_display_id
        # Run both taps inside one adb shell call so the gap stays strictly under Android's 300ms double-tap timeout
        extra_sleep = max(0.0, min(0.2, (float(interval_ms) - 60.0) / 1000.0))
        if extra_sleep > 0.005:
            cmd = f"input -d {disp} tap {x} {y}; sleep {extra_sleep:.3f}; input -d {disp} tap {x} {y}"
        else:
            cmd = f"input -d {disp} tap {x} {y}; input -d {disp} tap {x} {y}"
        self._shell("sh", "-c", cmd)

    def long_press(self, x_px: int, y_px: int, duration_ms: int = 800) -> None:
        ident = self.connect()
        x, y = self._to_adb_px(x_px, y_px)
        dur = max(300, int(duration_ms))
        self._shell("input", "-d", ident.logical_display_id, "swipe", x, y, x, y, dur)

    def swipe(self, x1_px: int, y1_px: int, x2_px: int, y2_px: int, duration_ms: int = 350) -> None:
        ident = self.connect()
        x1, y1 = self._to_adb_px(x1_px, y1_px)
        x2, y2 = self._to_adb_px(x2_px, y2_px)
        dur = max(50, int(duration_ms))
        disp = ident.logical_display_id

        # Fast flings (dur < 250ms, e.g. app drawer / notification pull) or zero-distance holds use native input swipe
        if dur < 250 or (x1 == x2 and y1 == y2):
            self._shell("input", "-d", disp, "swipe", x1, y1, x2, y2, dur)
            return

        # Controlled scroll/drag (dur >= 250ms):
        # 1) Emit a small ~28px slop-breaker MOVE right after DOWN so Android RecyclerView crosses touchSlop
        #    immediately instead of swallowing a large first jump.
        # 2) Interpolate ease-out MOVEs from the slop point to (x2, y2).
        # 3) Dwell 140ms + send a stationary MOVE at (x2, y2) before UP so VelocityTracker drains to 0 px/s.
        q_disp = shlex.quote(disp)
        dx, dy = x2 - x1, y2 - y1
        dist_px = (dx * dx + dy * dy) ** 0.5
        cmds: list[str] = [f"input -d {q_disp} motionevent DOWN {x1} {y1}"]
        sx, sy = x1, y1
        if dist_px > 60.0:
            slop_frac = min(0.15, 28.0 / dist_px)
            sx = int(round(x1 + dx * slop_frac))
            sy = int(round(y1 + dy * slop_frac))
            cmds.append(f"input -d {q_disp} motionevent MOVE {sx} {sy}")
        n_steps = 5
        extra_step_sleep = max(0.0, min(0.12, (dur - 400.0) / (1000.0 * n_steps)))
        for i in range(1, n_steps + 1):
            frac = i / float(n_steps)
            eased = 1.0 - (1.0 - frac) ** 2
            ix = int(round(sx + (x2 - sx) * eased))
            iy = int(round(sy + (y2 - sy) * eased))
            cmds.append(f"input -d {q_disp} motionevent MOVE {ix} {iy}")
            if extra_step_sleep >= 0.015 and i < n_steps:
                cmds.append(f"sleep {extra_step_sleep:.3f}")
        cmds.append("sleep 0.140")
        cmds.append(f"input -d {q_disp} motionevent MOVE {x2} {y2}")
        cmds.append(f"input -d {q_disp} motionevent UP {x2} {y2}")
        self._adb("shell", " && ".join(cmds))

    def press_key(self, key: str) -> None:
        ident = self.connect()
        norm = key.strip().lower()
        if norm.isdigit():
            code = int(norm)
        elif norm in KEYCODE_MAP:
            code = KEYCODE_MAP[norm]
        else:
            raise TocoValidationError(
                f"Unknown key {key!r}. Supported: {sorted(KEYCODE_MAP.keys())} or numeric Android keycode"
            )
        self._shell("input", "-d", ident.logical_display_id, "keyevent", code)

    def paste(self) -> None:
        ident = self.connect()
        # Verified 5/5 exact match on Pixel 8a Android 17 via Ctrl+V (KEYCODE_CTRL_LEFT=113, KEYCODE_V=50)
        try:
            self._shell("input", "-d", ident.logical_display_id, "keycombination", 113, 50)
        except DeviceError:
            # Fallback to KEYCODE_PASTE (279) on older Android builds without keycombination
            self._shell("input", "-d", ident.logical_display_id, "keyevent", 279)

    def select_all_and_delete(self) -> None:
        ident = self.connect()
        try:
            self._shell("input", "-d", ident.logical_display_id, "keycombination", 113, 29)
        except DeviceError:
            pass
        self._shell("input", "-d", ident.logical_display_id, "keyevent", 67)

    # --- M1 Streaming Touch (`input -d <display> motionevent DOWN|MOVE|UP|CANCEL` + TTL watchdog) ---

    def _atexit_cleanup(self) -> None:
        try:
            self.close()
        except Exception:
            pass
        try:
            if self._active_touch is not None:
                self.touch_up(cancel=True)
        except Exception:
            pass
        try:
            if self._active_recording is not None:
                rec = self._active_recording
                self._active_recording = None
                self._shell("kill", "-2", rec["pid"])
                if rec.get("prev_show_touches") is not None:
                    self._shell("settings", "put", "system", "show_touches", rec["prev_show_touches"])
                self._shell("rm", "-f", rec["remote_path"])
        except Exception:
            pass

    def _arm_touch_ttl(self, touch: _ActiveAdbTouch) -> None:
        if touch.timer is not None:
            touch.timer.cancel()
        tid = touch.touch_id

        def _on_ttl() -> None:
            try:
                with self._touch_lock:
                    if self._active_touch is not None and self._active_touch.touch_id == tid:
                        self.touch_up(tid, cancel=True)
            except Exception:
                pass

        timer = threading.Timer(max(1.0, touch.ttl_ms / 1000.0), _on_ttl)
        timer.daemon = True
        touch.timer = timer
        timer.start()

    def active_touch(self) -> dict[str, Any] | None:
        with self._touch_lock:
            t = self._active_touch
            if t is None:
                return None
            return {
                "touch_id": t.touch_id,
                "x_px": t.screen_x_px,
                "y_px": t.screen_y_px,
                "adb_x_px": t.x_px,
                "adb_y_px": t.y_px,
                "move_count": t.move_count,
                "ttl_ms": t.ttl_ms,
                "held_ms": round((time.monotonic() - t.started_at) * 1000.0, 1),
            }

    def touch_down(self, x_px: int, y_px: int, *, ttl_ms: int = 60000) -> str:
        ident = self.connect()
        ttl = max(1500, min(180000, int(ttl_ms)))
        sx_in, sy_in = int(x_px), int(y_px)
        x, y = self._to_adb_px(sx_in, sy_in)
        with self._touch_lock:
            if self._active_touch is not None:
                raise DeviceBusyError(
                    f"Touch stream {self._active_touch.touch_id!r} is already active at "
                    f"({self._active_touch.screen_x_px}, {self._active_touch.screen_y_px}). Call touch_up first."
                )
            self._shell("input", "-d", ident.logical_display_id, "motionevent", "DOWN", x, y)
            now = time.monotonic()
            touch_id = f"touch_{uuid.uuid4().hex[:8]}"
            touch = _ActiveAdbTouch(
                touch_id=touch_id,
                x_px=x,
                y_px=y,
                screen_x_px=sx_in,
                screen_y_px=sy_in,
                started_at=now,
                last_move_at=now,
                ttl_ms=ttl,
            )
            self._active_touch = touch
            self._arm_touch_ttl(touch)
            return touch_id

    def touch_move(
        self,
        touch_id: str,
        x_px: int,
        y_px: int,
        *,
        steps: int = 3,
        step_delay_ms: int = 25,
    ) -> None:
        ident = self.connect()
        sx_in, sy_in = int(x_px), int(y_px)
        tx, ty = self._to_adb_px(sx_in, sy_in)
        n_steps = max(1, min(12, int(steps)))
        delay_s = max(0.0, min(0.2, int(step_delay_ms) / 1000.0))
        with self._touch_lock:
            t = self._active_touch
            if t is None or t.touch_id != touch_id:
                raise DeviceError(f"No active touch stream matching touch_id={touch_id!r}")
            sx, sy = t.x_px, t.y_px
            cmds: list[str] = []
            for i in range(1, n_steps + 1):
                frac = i / float(n_steps)
                ix = int(round(sx + (tx - sx) * frac))
                iy = int(round(sy + (ty - sy) * frac))
                cmds.append(f"input -d {shlex.quote(ident.logical_display_id)} motionevent MOVE {ix} {iy}")
                if delay_s > 0 and i < n_steps:
                    cmds.append(f"sleep {delay_s:.3f}")
            # Execute interpolated MOVEs in one ADB shell round-trip to minimize wireless latency
            self._adb("shell", " && ".join(cmds))
            t.x_px = tx
            t.y_px = ty
            t.screen_x_px = sx_in
            t.screen_y_px = sy_in
            t.last_move_at = time.monotonic()
            t.move_count += n_steps
            self._arm_touch_ttl(t)

    def touch_move_path(
        self,
        touch_id: str,
        points_px: list[tuple[int, int]],
        *,
        steps_per_segment: int = 4,
        step_delay_ms: int = 22,
    ) -> None:
        """Smoothly glide an active held finger across multiple turning waypoints in one batched shell call."""
        ident = self.connect()
        if not points_px:
            return
        n_steps = max(1, min(10, int(steps_per_segment)))
        delay_s = max(0.0, min(0.15, int(step_delay_ms) / 1000.0))
        with self._touch_lock:
            t = self._active_touch
            if t is None or t.touch_id != touch_id:
                raise DeviceError(f"No active touch stream matching touch_id={touch_id!r}")
            cur_x, cur_y = t.x_px, t.y_px
            last_raw_x, last_raw_y = t.screen_x_px, t.screen_y_px
            cmds: list[str] = []
            total_moves = 0
            disp = shlex.quote(ident.logical_display_id)
            for seg_idx, (raw_x, raw_y) in enumerate(points_px):
                last_raw_x, last_raw_y = int(raw_x), int(raw_y)
                tx, ty = self._to_adb_px(last_raw_x, last_raw_y)
                for i in range(1, n_steps + 1):
                    frac = i / float(n_steps)
                    ix = int(round(cur_x + (tx - cur_x) * frac))
                    iy = int(round(cur_y + (ty - cur_y) * frac))
                    cmds.append(f"input -d {disp} motionevent MOVE {ix} {iy}")
                    total_moves += 1
                    is_last = (seg_idx == len(points_px) - 1) and (i == n_steps)
                    if delay_s > 0 and not is_last:
                        cmds.append(f"sleep {delay_s:.3f}")
                cur_x, cur_y = tx, ty

            self._adb("shell", " && ".join(cmds), timeout_s=max(self._command_timeout_s, 30.0))
            t.x_px = cur_x
            t.y_px = cur_y
            t.screen_x_px = last_raw_x
            t.screen_y_px = last_raw_y
            t.last_move_at = time.monotonic()
            t.move_count += total_moves
            self._arm_touch_ttl(t)

    def touch_up(self, touch_id: str | None = None, *, cancel: bool = False) -> dict[str, Any]:
        ident = self.connect()
        with self._touch_lock:
            t = self._active_touch
            if t is None:
                raise DeviceError("No active touch stream to release")
            if touch_id is not None and t.touch_id != touch_id:
                raise DeviceError(
                    f"Active touch_id is {t.touch_id!r}, does not match requested {touch_id!r}"
                )
            if t.timer is not None:
                t.timer.cancel()
                t.timer = None
            action = "CANCEL" if cancel else "UP"
            try:
                self._shell("input", "-d", ident.logical_display_id, "motionevent", action, t.x_px, t.y_px)
            finally:
                self._active_touch = None
            return {
                "touch_id": t.touch_id,
                "action": action,
                "x_px": t.screen_x_px,
                "y_px": t.screen_y_px,
                "adb_x_px": t.x_px,
                "adb_y_px": t.y_px,
                "move_count": t.move_count,
                "held_ms": round((time.monotonic() - t.started_at) * 1000.0, 1),
            }

    # --- Physical Display MP4 Screen Recording (SIGINT-finalized + show_touches restore) ---

    def start_screen_recording(
        self,
        *,
        bit_rate: int = 6_000_000,
        time_limit_s: int = 180,
        show_touches: bool = True,
    ) -> dict[str, Any]:
        ident = self.connect()
        if self._active_recording is not None:
            raise DeviceBusyError("A screen recording is already active on this driver")

        prev_show: str | None = None
        if show_touches:
            try:
                raw_prev = self._shell("settings", "get", "system", "show_touches")
                prev_show = "1" if raw_prev.strip() == "1" else "0"
                self._shell("settings", "put", "system", "show_touches", "1")
            except DeviceError:
                prev_show = None

        remote_path = f"/sdcard/Download/toco_rec_{uuid.uuid4().hex[:8]}.mp4"
        cmd_args = ["screenrecord"]
        if ident.physical_display_id:
            cmd_args.extend(["--display-id", ident.physical_display_id])
        cmd_args.extend(
            [
                "--bit-rate",
                str(max(1_000_000, int(bit_rate))),
                "--time-limit",
                str(max(5, min(180, int(time_limit_s)))),
                remote_path,
            ]
        )
        bg_cmd = f"{shlex.join(cmd_args)} </dev/null >/dev/null 2>&1 & echo $!"
        try:
            out = self._adb("shell", bg_cmd).decode(errors="replace").strip()
            lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
            if not lines or not lines[-1].isdigit():
                raise DeviceError(f"Failed to parse screenrecord PID from output: {out[:200]!r}")
            pid = int(lines[-1])
        except Exception as exc:
            if prev_show is not None:
                try:
                    self._shell("settings", "put", "system", "show_touches", prev_show)
                except DeviceError:
                    pass
            if isinstance(exc, DeviceError):
                raise
            raise DeviceError(f"Failed to start screen recording: {exc}") from exc
        time.sleep(0.6)
        self._active_recording = {
            "pid": pid,
            "remote_path": remote_path,
            "started_at": time.monotonic(),
            "prev_show_touches": prev_show,
            "display_id": ident.physical_display_id or ident.logical_display_id,
        }
        return {
            "ok": True,
            "pid": pid,
            "remote_path": remote_path,
            "show_touches": show_touches,
            "display_id": self._active_recording["display_id"],
        }

    def stop_screen_recording(self, output_path: Path) -> dict[str, Any]:
        self.connect()
        rec = self._active_recording
        if rec is None:
            raise DeviceError("No active screen recording to stop")
        self._active_recording = None
        duration_s = round(time.monotonic() - rec["started_at"], 2)
        try:
            # SIGINT cleanly finalizes the MP4 moov atom
            try:
                self._shell("kill", "-2", rec["pid"])
            except DeviceError:
                pass
            time.sleep(1.3)
            out = Path(output_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            self._adb("pull", rec["remote_path"], str(out), timeout_s=45.0)
            size_bytes = out.stat().st_size if out.is_file() else 0
            return {
                "ok": size_bytes > 0,
                "output_path": str(out),
                "bytes": size_bytes,
                "duration_s": duration_s,
            }
        finally:
            if rec.get("prev_show_touches") is not None:
                try:
                    self._shell("settings", "put", "system", "show_touches", rec["prev_show_touches"])
                except DeviceError:
                    pass
            try:
                self._shell("rm", "-f", rec["remote_path"])
            except DeviceError:
                pass

    @staticmethod
    def _is_bridge_unreachable_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        # Only auto-start bridge on connection/refused/timeout errors, never on auth/token/HTTP 4xx errors
        if any(tok in msg for tok in ("http 401", "http 403", "token", "unauthorized", "ack mismatch")):
            return False
        return any(
            tok in msg
            for tok in (
                "connection refused",
                "errno 61",
                "timed out",
                "urlopen error",
                "connection reset",
                "failed to connect",
                "remote end closed",
            )
        )

    def ensure_bridge_ready(self, *, return_to_previous: bool = True, wait_timeout_s: float = 4.0) -> dict[str, Any]:
        """Ensure the LAN ClipboardBridge service is up BEFORE opening IME/focusing inputs."""
        if self._bridge is None:
            return {"ok": False, "restarted": False, "error": "bridge_not_configured"}
        cur = self.bridge_health()
        if cur.get("ok"):
            return {"ok": True, "restarted": False, "health": cur}
        res = self.start_bridge(return_to_previous=return_to_previous, wait_timeout_s=wait_timeout_s)
        return {
            "ok": bool(res.get("started") or res.get("already_running")),
            "restarted": bool(res.get("started")),
            "health": res.get("health"),
        }

    def set_clipboard(self, text: str) -> dict[str, Any]:
        if self._bridge is None:
            raise DeviceError("ClipboardBridgeClient is not configured on AdbDriver")
        try:
            return self._bridge.set_clipboard(text)
        except DeviceError as exc:
            # Auto-heal once ONLY if the LAN ClipboardBridge foreground service is unreachable
            if self._is_bridge_unreachable_error(exc):
                try:
                    started = self.start_bridge(return_to_previous=True, wait_timeout_s=4.0)
                    if started.get("started") or started.get("already_running"):
                        return self._bridge.set_clipboard(text)
                except Exception:
                    pass
            raise

    def clear_clipboard(self) -> dict[str, Any]:
        if self._bridge is None:
            raise DeviceError("ClipboardBridgeClient is not configured on AdbDriver")
        try:
            return self._bridge.clear_clipboard()
        except DeviceError as exc:
            if self._is_bridge_unreachable_error(exc):
                try:
                    started = self.start_bridge(return_to_previous=True, wait_timeout_s=4.0)
                    if started.get("started") or started.get("already_running"):
                        return self._bridge.clear_clipboard()
                except Exception:
                    pass
            raise

    def is_ime_visible(self) -> bool | None:
        self.connect()
        try:
            out = self._shell("dumpsys", "input_method")
        except DeviceError:
            return None
        m = re.search(r"mInputShown=(true|false)", out)
        if m:
            return m.group(1) == "true"
        return None

    def wlan_ip(self) -> str | None:
        self.connect()
        try:
            out = self._shell("ip", "-4", "addr", "show", "wlan0")
        except DeviceError:
            return None
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", out)
        return m.group(1) if m else None

    def bridge_health(self) -> dict[str, Any]:
        if self._bridge is None:
            return {"ok": False, "error": "bridge_not_configured"}
        bh = self._bridge.health()
        bh["has_token"] = self._bridge.has_token
        return bh

    def start_bridge(self, *, return_to_previous: bool = True, wait_timeout_s: float = 5.0) -> dict[str, Any]:
        """Start `dev.autophone.clipboardbridge` foreground service and verify `/health`."""
        ident = self.connect()
        if self._bridge is None:
            raise DeviceError("ClipboardBridgeClient is not configured on AdbDriver")
        cur = self.bridge_health()
        if cur.get("ok"):
            return {"started": False, "already_running": True, "health": cur}

        self._shell(
            "am",
            "start",
            "--display",
            ident.logical_display_id,
            "-n",
            "dev.autophone.clipboardbridge/.BridgeActivity",
        )
        deadline = time.monotonic() + max(1.0, float(wait_timeout_s))
        last_health = cur
        while time.monotonic() < deadline:
            time.sleep(0.25)
            last_health = self.bridge_health()
            if last_health.get("ok"):
                break
        if return_to_previous and last_health.get("ok"):
            try:
                # Only send BACK if BridgeActivity actually stayed in foreground; never blindly close target app dialogs
                fg = self.foreground_app()
                if str(fg.get("package") or "") == "dev.autophone.clipboardbridge":
                    self.press_key("back")
                    time.sleep(0.25)
            except Exception:
                pass
        return {
            "started": bool(last_health.get("ok")),
            "already_running": False,
            "wlan_ip": self.wlan_ip(),
            "health": last_health,
        }

    def stop_bridge(self) -> None:
        self.connect()
        self._shell("am", "force-stop", "dev.autophone.clipboardbridge")

    def sync_bridge_token(self, dest_path: Path) -> Path:
        """Query Bearer token via ADB-shell-restricted ContentProvider and store at mode 0600."""
        self.connect()
        out = self._shell(
            "content",
            "query",
            "--uri",
            "content://dev.autophone.clipboardbridge/token",
        )
        m = re.search(r"token=([^\s,]+)", out)
        if not m:
            raise DeviceError(
                "Could not query bridge token from content://dev.autophone.clipboardbridge/token "
                "(is dev.autophone.clipboardbridge installed?)"
            )
        token = m.group(1).strip()
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(dest.parent, 0o700)
        except OSError:
            pass
        fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (token + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        if self._bridge is not None:
            self._bridge.set_token(token)
        return dest

    def check_health(self) -> dict[str, Any]:
        report: dict[str, Any] = {
            "driver": "adb",
            "screenshot_source": "uvc" if self._uvc_device_index is not None else "adb_screencap",
            "adb_ok": False,
            "bridge": None,
        }
        try:
            devices = list_adb_devices()
            report["adb_devices"] = [
                {"serial": d["serial"], "state": d.get("state"), "model": d.get("model")}
                for d in devices
            ]
            ident = self.connect()
            fg = self.foreground_app()
            report["adb_ok"] = True
            report["identity"] = ident.model_dump()
            if self._uvc_device_index is not None:
                report["uvc_device_index"] = self._uvc_device_index
                report["physical_screen_size"] = [self._phys_w, self._phys_h]
                report["capture_screen_size"] = [ident.screen_width, ident.screen_height]
            report["foreground"] = fg
            report["wlan_ip"] = self.wlan_ip()
            report["ime_visible"] = self.is_ime_visible()
        except Exception as exc:
            report["adb_error"] = f"{type(exc).__name__}: {exc}"

        if self._bridge is not None:
            bh = self._bridge.health()
            bh["has_token"] = self._bridge.has_token
            wlan = report.get("wlan_ip")
            ep = str(bh.get("endpoint") or "")
            if wlan and ep and str(wlan) not in ep:
                bh["wlan_ip_mismatch_warning"] = (
                    f"Device wlan0 IP is {wlan}, which differs from configured bridge endpoint {ep}"
                )
            report["bridge"] = bh
        return report
