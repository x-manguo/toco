"""Mac <-> ESP32-S3 UART transport client (COBS + CRC16 + backpressure + keepalive)."""
from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
import glob
import struct
import threading
import time
from typing import Callable

import serial
from serial.tools import list_ports

from toco.core.types import DeviceError
from .protocol import (
    BleOp,
    BleState,
    ErrCode,
    EventCode,
    KeyEvent,
    MsgType,
    OsProfile,
    PlayerState,
    TouchEndMode,
    TouchFrame,
    USB_WAKE_FLAG_PRESS_OK,
    USB_WAKE_FLAG_RELEASE_OK,
    USB_WAKE_FLAG_REMOTE_WAKEUP_EN,
    USB_WAKE_FLAG_RESUMED_OK,
    USB_WAKE_FLAG_RESUME_SENT,
    USB_WAKE_FLAG_USB_MOUNTED,
    USB_WAKE_FLAG_WAS_SUSPENDED,
    UsbAction,
    UsbWakeRc,
    pack_key_seq_payload,
    pack_touch_stream_chunks,
    pack_usb_key_combo,
    pack_usb_mouse_button,
    pack_usb_mouse_click,
    pack_usb_mouse_drag,
    pack_usb_mouse_move,
    pack_usb_mouse_reset,
    pack_usb_mouse_scroll,
    pack_wire_frame,
    unpack_wire_frame,
)

WCH_CH343_VID = 0x1A86
WCH_CH343_PID = 0x55D3
DEFAULT_BAUD = 921600


@dataclass(slots=True)
class HelloInfo:
    fw_version: str
    max_contacts: int
    ring_cap: int
    usb_mounted: bool
    ble_state: BleState
    persona_id: str
    os_profile: OsProfile = OsProfile.ANDROID


@dataclass(slots=True)
class StatusInfo:
    usb_mounted: bool
    ble_state: BleState
    player_state: PlayerState
    active_contacts: int
    free_frames: int
    uptime_ms: int
    usb_suspended: bool = False
    remote_wakeup_en: bool = False
    os_profile: OsProfile = OsProfile.ANDROID


@dataclass(slots=True)
class ProfileInfo:
    profile: OsProfile
    usb_mounted: bool
    usb_suspended: bool
    remote_wakeup_en: bool
    vid: int
    pid: int
    changed: bool = False
    rebooting: bool = False


@dataclass(slots=True)
class UsbMouseResult:
    ok: bool
    rc: UsbWakeRc
    elapsed_ms: int
    frames_sent: int


@dataclass(slots=True)
class UsbWakeResult:
    ok: bool
    rc: UsbWakeRc
    elapsed_ms: int
    flags: int
    usb_mounted: bool
    was_suspended: bool
    remote_wakeup_en: bool
    resume_sent: bool
    resumed_ok: bool
    press_ok: bool
    release_ok: bool


@dataclass(slots=True)
class AckReceipt:
    seq: int
    free_frames: int
    state: int


@dataclass(slots=True)
class DoneReceipt:
    seq: int
    elapsed_ms: int
    frames_played: int
    final_state: int


class Esp32ProtocolError(DeviceError):
    def __init__(self, message: str, *, err_code: int | None = None, detail: int = 0):
        super().__init__(message)
        self.err_code = err_code
        self.detail = detail


def discover_esp32_port() -> str | None:
    """Auto-discover the CH343 UART port of the dual-USB ESP32-S3 board."""
    for p in list_ports.comports():
        if p.vid == WCH_CH343_VID and p.pid == WCH_CH343_PID:
            return p.device
    for p in list_ports.comports():
        desc = (p.description or "").lower()
        if "single serial" in desc or "ch343" in desc or "cp210" in desc:
            return p.device
    matches = sorted(glob.glob("/dev/cu.usbmodem*"))
    return matches[0] if matches else None


class Esp32Link:
    """Thread-safe serial client for Toco Wire Protocol v1."""

    def __init__(
        self,
        port: str | None = None,
        *,
        baudrate: int = DEFAULT_BAUD,
        on_event: Callable[[EventCode, int], None] | None = None,
    ) -> None:
        self.port = port or discover_esp32_port()
        if not self.port:
            raise DeviceError("No ESP32-S3 UART serial port found (expected CH343 /dev/cu.usbmodem*)")
        self.baudrate = baudrate
        self._on_event = on_event

        self._ser: serial.Serial | None = None
        self._tx_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._seq = 1

        self._pending_ack: dict[int, Future[AckReceipt]] = {}
        self._pending_done: dict[int, Future[DoneReceipt]] = {}
        self._pending_rsp: dict[int, Future[tuple[int, bytes]]] = {}

        self._stop_evt = threading.Event()
        self._rx_thread: threading.Thread | None = None
        self._keepalive_stop = threading.Event()
        self._keepalive_thread: threading.Thread | None = None
        self._keepalive_ttl_ms = 15000

        self.last_free_frames: int = 512
        self.events: list[tuple[float, EventCode, int]] = []

    def open(self) -> None:
        if self._ser is not None and self._ser.is_open:
            return
        # On macOS CH343 auto-download circuits, keep default DTR=True, RTS=True on open.
        # Clearing DTR before RTS transiently enters (DTR=0, RTS=1) which pulls EN low and resets ESP32!
        ser = serial.Serial(self.port, baudrate=self.baudrate, timeout=0.05)
        ser.reset_input_buffer()
        self._ser = ser

        self._stop_evt.clear()
        self._rx_thread = threading.Thread(target=self._rx_loop, name="esp32-rx", daemon=True)
        self._rx_thread.start()

    def close(self) -> None:
        self.stop_keepalive()
        self._stop_evt.set()
        if self._rx_thread is not None:
            self._rx_thread.join(timeout=1.0)
            self._rx_thread = None
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None

    def __enter__(self) -> "Esp32Link":
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _next_seq(self) -> int:
        with self._state_lock:
            seq = self._seq
            self._seq = 1 if self._seq >= 0xFFFE else self._seq + 1
            return seq

    def _write_frame(self, msg_type: MsgType, seq: int, payload: bytes = b"") -> None:
        if self._ser is None or not self._ser.is_open:
            raise DeviceError("ESP32 serial link is not open")
        wire = pack_wire_frame(msg_type, seq, payload)
        with self._tx_lock:
            self._ser.write(wire)
            self._ser.flush()

    def _fail_seq(self, seq: int, exc: Exception) -> None:
        with self._state_lock:
            for tbl in (self._pending_ack, self._pending_done, self._pending_rsp):
                fut = tbl.pop(seq, None)
                if fut is not None and not fut.done():
                    fut.set_exception(exc)

    def _rx_loop(self) -> None:
        buf = bytearray()
        while not self._stop_evt.is_set():
            ser = self._ser
            if ser is None or not ser.is_open:
                break
            try:
                chunk = ser.read(ser.in_waiting or 1)
            except Exception:
                break
            if not chunk:
                continue
            for b in chunk:
                if b == 0:
                    if buf:
                        try:
                            mtype, seq, payload = unpack_wire_frame(bytes(buf))
                            self._handle_rx_frame(mtype, seq, payload)
                        except ValueError:
                            pass  # Drop boot noise or corrupted frame safely
                        buf.clear()
                else:
                    if len(buf) < 1200:
                        buf.append(b)
                    else:
                        buf.clear()

    def _handle_rx_frame(self, mtype: int, seq: int, payload: bytes) -> None:
        if mtype == MsgType.ACK and len(payload) >= 5:
            ack_seq, free_frames, st = struct.unpack("<HHB", payload[:5])
            self.last_free_frames = free_frames
            with self._state_lock:
                fut = self._pending_ack.pop(ack_seq, None)
            if fut and not fut.done():
                fut.set_result(AckReceipt(seq=ack_seq, free_frames=free_frames, state=st))
            return

        if mtype == MsgType.DONE and len(payload) >= 9:
            done_seq, elapsed_ms, frames_played, final_state = struct.unpack("<HIHB", payload[:9])
            with self._state_lock:
                fut = self._pending_done.pop(done_seq, None)
            if fut and not fut.done():
                fut.set_result(
                    DoneReceipt(
                        seq=done_seq,
                        elapsed_ms=elapsed_ms,
                        frames_played=frames_played,
                        final_state=final_state,
                    )
                )
            return

        if mtype in (MsgType.HELLO_ACK, MsgType.STATUS_RSP, MsgType.PROFILE_RSP):
            with self._state_lock:
                fut = self._pending_rsp.pop(seq, None)
            if fut and not fut.done():
                fut.set_result((mtype, payload))
            return

        if mtype == MsgType.ERR and len(payload) >= 5:
            err_seq, err_code, detail = struct.unpack("<HBH", payload[:5])
            try:
                name = ErrCode(err_code).name
            except ValueError:
                name = f"UNKNOWN_{err_code}"
            exc = Esp32ProtocolError(
                f"ESP32 returned ERR {name} (code={err_code}, detail={detail}) for seq={err_seq}",
                err_code=err_code,
                detail=detail,
            )
            self._fail_seq(err_seq, exc)
            return

        if mtype == MsgType.EVENT and len(payload) >= 5:
            ev_code_raw, detail = struct.unpack("<BI", payload[:5])
            try:
                ev_code = EventCode(ev_code_raw)
            except ValueError:
                return
            self.events.append((time.time(), ev_code, detail))
            if self._on_event is not None:
                try:
                    self._on_event(ev_code, detail)
                except Exception:
                    pass

    # --- Public Commands ---

    def hello(self, timeout_s: float = 2.0) -> HelloInfo:
        seq = self._next_seq()
        fut: Future[tuple[int, bytes]] = Future()
        with self._state_lock:
            self._pending_rsp[seq] = fut
        self._write_frame(MsgType.HELLO, seq, bytes([0x01, 0x00]))
        try:
            mtype, payload = fut.result(timeout=timeout_s)
        except FutureTimeoutError as e:
            self._pending_rsp.pop(seq, None)
            raise DeviceError(f"ESP32 HELLO timed out on {self.port}") from e
        if mtype != MsgType.HELLO_ACK or len(payload) < 40:
            raise DeviceError(f"Unexpected HELLO response ({mtype}, len={len(payload)})")
        maj, minor, patch, max_c, ring_cap, usb_m, ble_s = struct.unpack("<BBBBHBB", payload[:8])
        persona = payload[8:40].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        os_prof = OsProfile(payload[40]) if len(payload) >= 41 and payload[40] in (0, 1) else OsProfile.ANDROID
        self.last_free_frames = ring_cap
        return HelloInfo(
            fw_version=f"{maj}.{minor}.{patch}",
            max_contacts=max_c,
            ring_cap=ring_cap,
            usb_mounted=bool(usb_m),
            ble_state=BleState(ble_s),
            persona_id=persona,
            os_profile=os_prof,
        )

    def status(self, timeout_s: float = 2.0) -> StatusInfo:
        seq = self._next_seq()
        fut: Future[tuple[int, bytes]] = Future()
        with self._state_lock:
            self._pending_rsp[seq] = fut
        self._write_frame(MsgType.STATUS, seq)
        try:
            mtype, payload = fut.result(timeout=timeout_s)
        except FutureTimeoutError as e:
            self._pending_rsp.pop(seq, None)
            raise DeviceError(f"ESP32 STATUS timed out on {self.port}") from e
        if mtype != MsgType.STATUS_RSP or len(payload) < 10:
            raise DeviceError(f"Unexpected STATUS response ({mtype}, len={len(payload)})")
        usb_m, ble_s, pst, active_c, free_f, uptime_ms = struct.unpack("<BBBBHI", payload[:10])
        usb_susp = bool(payload[10]) if len(payload) >= 12 else False
        rwu_en = bool(payload[11]) if len(payload) >= 12 else False
        os_prof = OsProfile(payload[12]) if len(payload) >= 13 and payload[12] in (0, 1) else OsProfile.ANDROID
        self.last_free_frames = free_f
        return StatusInfo(
            usb_mounted=bool(usb_m),
            ble_state=BleState(ble_s),
            player_state=PlayerState(pst),
            active_contacts=active_c,
            free_frames=free_f,
            uptime_ms=uptime_ms,
            usb_suspended=usb_susp,
            remote_wakeup_en=rwu_en,
            os_profile=os_prof,
        )

    def _parse_profile_rsp(self, payload: bytes) -> ProfileInfo:
        if len(payload) < 10:
            raise DeviceError(f"Unexpected PROFILE_RSP length={len(payload)}")
        prof_raw, usb_m, usb_s, rwu, vid, pid, changed, rebooting = struct.unpack("<BBBBHHBB", payload[:10])
        return ProfileInfo(
            profile=OsProfile(prof_raw),
            usb_mounted=bool(usb_m),
            usb_suspended=bool(usb_s),
            remote_wakeup_en=bool(rwu),
            vid=int(vid),
            pid=int(pid),
            changed=bool(changed),
            rebooting=bool(rebooting),
        )

    def get_profile(self, timeout_s: float = 2.0) -> ProfileInfo:
        seq = self._next_seq()
        fut: Future[tuple[int, bytes]] = Future()
        with self._state_lock:
            self._pending_rsp[seq] = fut
        self._write_frame(MsgType.GET_PROFILE, seq)
        try:
            mtype, payload = fut.result(timeout=timeout_s)
        except FutureTimeoutError as e:
            self._pending_rsp.pop(seq, None)
            raise DeviceError(f"ESP32 GET_PROFILE timed out on {self.port}") from e
        if mtype != MsgType.PROFILE_RSP:
            raise DeviceError(f"Unexpected GET_PROFILE response ({mtype})")
        return self._parse_profile_rsp(payload)

    def set_profile(
        self,
        profile: OsProfile,
        *,
        wait_reboot: bool = True,
        reboot_timeout_s: float = 5.0,
        timeout_s: float = 2.0,
    ) -> ProfileInfo:
        seq = self._next_seq()
        fut: Future[tuple[int, bytes]] = Future()
        with self._state_lock:
            self._pending_rsp[seq] = fut
        self._write_frame(MsgType.SET_PROFILE, seq, struct.pack("<B", int(profile)))
        try:
            mtype, payload = fut.result(timeout=timeout_s)
        except FutureTimeoutError as e:
            self._pending_rsp.pop(seq, None)
            raise DeviceError(f"ESP32 SET_PROFILE timed out on {self.port}") from e
        if mtype != MsgType.PROFILE_RSP:
            raise DeviceError(f"Unexpected SET_PROFILE response ({mtype})")
        rsp = self._parse_profile_rsp(payload)
        if rsp.rebooting and wait_reboot:
            # Wait briefly for ESP32 soft restart & TinyUSB re-enumeration, then poll get_profile
            time.sleep(0.35)
            deadline = time.monotonic() + float(reboot_timeout_s)
            last_err: Exception | None = None
            while time.monotonic() < deadline:
                try:
                    cur = self.get_profile(timeout_s=0.6)
                    if cur.profile == profile:
                        cur.changed = True
                        cur.rebooting = True
                        return cur
                except Exception as exc:
                    last_err = exc
                time.sleep(0.15)
            raise DeviceError(f"ESP32 did not come back after switching to {profile.name}: {last_err}")
        return rsp

    def play_touch_frames(
        self,
        frames: list[TouchFrame],
        *,
        end_mode: TouchEndMode = TouchEndMode.RELEASE,
        ttl_ms: int = 15000,
        timeout_s: float | None = None,
    ) -> DoneReceipt:
        chunks = pack_touch_stream_chunks(frames, end_mode=end_mode, ttl_ms=ttl_ms)
        total_dt_s = sum(f.dt_ms for f in frames) / 1000.0
        wait_timeout = timeout_s if timeout_s is not None else max(3.0, total_dt_s + 3.0)

        last_done_fut: Future[DoneReceipt] | None = None
        last_seq = 0
        for idx, (mode, payload) in enumerate(chunks):
            seq = self._next_seq()
            ack_fut: Future[AckReceipt] = Future()
            with self._state_lock:
                self._pending_ack[seq] = ack_fut
                if mode != TouchEndMode.CONTINUE:
                    last_done_fut = Future()
                    self._pending_done[seq] = last_done_fut
                    last_seq = seq
            # Simple backpressure retry if queue is momentarily full
            deadline = time.monotonic() + wait_timeout
            while True:
                self._write_frame(MsgType.TOUCH_STREAM, seq, payload)
                try:
                    ack = ack_fut.result(timeout=min(1.5, max(0.2, deadline - time.monotonic())))
                    break
                except Esp32ProtocolError as err:
                    if err.err_code == ErrCode.QUEUE_FULL and time.monotonic() < deadline:
                        time.sleep(0.05)
                        ack_fut = Future()
                        with self._state_lock:
                            self._pending_ack[seq] = ack_fut
                            if mode != TouchEndMode.CONTINUE and last_done_fut is not None:
                                last_done_fut = Future()
                                self._pending_done[seq] = last_done_fut
                        continue
                    raise
                except FutureTimeoutError as e:
                    self._pending_ack.pop(seq, None)
                    self._pending_done.pop(seq, None)
                    raise DeviceError(f"ESP32 TOUCH_STREAM ACK timeout (chunk {idx + 1}/{len(chunks)})") from e

            if ack.free_frames < 48 and idx + 1 < len(chunks):
                time.sleep(0.04)

        assert last_done_fut is not None
        try:
            receipt = last_done_fut.result(timeout=wait_timeout)
        except FutureTimeoutError as e:
            self._pending_done.pop(last_seq, None)
            raise DeviceError(f"ESP32 TOUCH_STREAM DONE timeout after {wait_timeout:.1f}s") from e

        if end_mode == TouchEndMode.HOLD:
            self.start_keepalive(ttl_ms=ttl_ms)
        else:
            self.stop_keepalive()
        return receipt

    def keepalive(self, ttl_ms: int = 15000, timeout_s: float = 1.5) -> AckReceipt:
        seq = self._next_seq()
        fut: Future[AckReceipt] = Future()
        with self._state_lock:
            self._pending_ack[seq] = fut
        self._write_frame(MsgType.TOUCH_KEEPALIVE, seq, struct.pack("<H", max(1000, min(30000, ttl_ms))))
        try:
            return fut.result(timeout=timeout_s)
        except FutureTimeoutError as e:
            self._pending_ack.pop(seq, None)
            raise DeviceError("ESP32 TOUCH_KEEPALIVE timeout") from e

    def start_keepalive(self, ttl_ms: int = 15000) -> None:
        self._keepalive_ttl_ms = max(3000, min(30000, int(ttl_ms)))
        if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
            return
        self._keepalive_stop.clear()

        def _loop() -> None:
            interval = max(1.0, (self._keepalive_ttl_ms / 1000.0) * 0.4)
            while not self._keepalive_stop.wait(interval):
                try:
                    self.keepalive(ttl_ms=self._keepalive_ttl_ms)
                except Exception:
                    break

        self._keepalive_thread = threading.Thread(target=_loop, name="esp32-keepalive", daemon=True)
        self._keepalive_thread.start()

    def stop_keepalive(self) -> None:
        self._keepalive_stop.set()
        if self._keepalive_thread is not None:
            self._keepalive_thread.join(timeout=0.5)
            self._keepalive_thread = None

    def _decode_usb_wake_done(self, done: DoneReceipt) -> UsbWakeResult:
        flags = int(done.frames_played)
        try:
            rc = UsbWakeRc(done.final_state)
        except ValueError:
            rc = UsbWakeRc.REPORT_FAILED
        return UsbWakeResult(
            ok=(rc == UsbWakeRc.OK),
            rc=rc,
            elapsed_ms=int(done.elapsed_ms),
            flags=flags,
            usb_mounted=bool(flags & USB_WAKE_FLAG_USB_MOUNTED),
            was_suspended=bool(flags & USB_WAKE_FLAG_WAS_SUSPENDED),
            remote_wakeup_en=bool(flags & USB_WAKE_FLAG_REMOTE_WAKEUP_EN),
            resume_sent=bool(flags & USB_WAKE_FLAG_RESUME_SENT),
            resumed_ok=bool(flags & USB_WAKE_FLAG_RESUMED_OK),
            press_ok=bool(flags & USB_WAKE_FLAG_PRESS_OK),
            release_ok=bool(flags & USB_WAKE_FLAG_RELEASE_OK),
        )

    def _send_ack_done(self, msg_type: MsgType, payload: bytes = b"", *, timeout_s: float = 3.0) -> DoneReceipt:
        seq = self._next_seq()
        ack_fut: Future[AckReceipt] = Future()
        done_fut: Future[DoneReceipt] = Future()
        with self._state_lock:
            self._pending_ack[seq] = ack_fut
            self._pending_done[seq] = done_fut
        self._write_frame(msg_type, seq, payload)
        try:
            ack_fut.result(timeout=1.5)
            return done_fut.result(timeout=timeout_s)
        except FutureTimeoutError as e:
            self._pending_ack.pop(seq, None)
            self._pending_done.pop(seq, None)
            raise DeviceError(f"ESP32 {msg_type.name} timeout") from e

    def usb_wake(self, timeout_s: float = 3.0) -> UsbWakeResult:
        """Trigger USB Remote Wakeup (if suspended) + OS-appropriate idempotent wake (Android 0x83 / iOS Left Ctrl)."""
        done = self._send_ack_done(MsgType.USB_WAKE, b"", timeout_s=timeout_s)
        return self._decode_usb_wake_done(done)

    def usb_action(self, action: UsbAction, timeout_s: float = 3.0) -> UsbWakeResult:
        """Execute a unified dual-OS USB HID system/consumer action (WAKE/SLEEP/HOME/BACK/VOL/MENU)."""
        done = self._send_ack_done(MsgType.USB_ACTION, struct.pack("<B", int(action)), timeout_s=timeout_s)
        return self._decode_usb_wake_done(done)

    def usb_sleep(self, timeout_s: float = 3.0) -> UsbWakeResult:
        return self.usb_action(UsbAction.SLEEP, timeout_s=timeout_s)

    def usb_home(self, timeout_s: float = 3.0) -> UsbWakeResult:
        return self.usb_action(UsbAction.HOME, timeout_s=timeout_s)

    def usb_back(self, timeout_s: float = 3.0) -> UsbWakeResult:
        return self.usb_action(UsbAction.BACK, timeout_s=timeout_s)

    def _usb_mouse_cmd(self, payload: bytes, timeout_s: float = 5.0) -> UsbMouseResult:
        done = self._send_ack_done(MsgType.USB_MOUSE, payload, timeout_s=timeout_s)
        try:
            rc = UsbWakeRc(done.final_state)
        except ValueError:
            rc = UsbWakeRc.REPORT_FAILED
        return UsbMouseResult(
            ok=(rc == UsbWakeRc.OK),
            rc=rc,
            elapsed_ms=int(done.elapsed_ms),
            frames_sent=int(done.frames_played),
        )

    def usb_mouse_reset(self, frames: int = 18, step_ms: int = 8, timeout_s: float = 3.0) -> UsbMouseResult:
        return self._usb_mouse_cmd(pack_usb_mouse_reset(frames=frames, step_ms=step_ms), timeout_s=timeout_s)

    def usb_mouse_move(
        self,
        dx: int,
        dy: int,
        *,
        max_step: int = 5,
        step_ms: int = 8,
        buttons: int = 0,
        timeout_s: float = 8.0,
    ) -> UsbMouseResult:
        return self._usb_mouse_cmd(
            pack_usb_mouse_move(dx, dy, max_step=max_step, step_ms=step_ms, buttons=buttons),
            timeout_s=timeout_s,
        )

    def usb_mouse_click(
        self,
        buttons: int = 1,
        *,
        hold_ms: int = 0,
        count: int = 1,
        timeout_s: float = 5.0,
    ) -> UsbMouseResult:
        return self._usb_mouse_cmd(
            pack_usb_mouse_click(buttons=buttons, hold_ms=hold_ms, count=count),
            timeout_s=timeout_s,
        )

    def usb_mouse_scroll(
        self,
        vertical: int = 0,
        horizontal: int = 0,
        *,
        step_ms: int = 16,
        timeout_s: float = 5.0,
    ) -> UsbMouseResult:
        return self._usb_mouse_cmd(
            pack_usb_mouse_scroll(vertical=vertical, horizontal=horizontal, step_ms=step_ms),
            timeout_s=timeout_s,
        )

    def usb_mouse_drag(
        self,
        dx: int,
        dy: int,
        *,
        max_step: int = 5,
        step_ms: int = 8,
        pre_hold_ms: int = 65,
        post_hold_ms: int = 55,
        timeout_s: float = 10.0,
    ) -> UsbMouseResult:
        return self._usb_mouse_cmd(
            pack_usb_mouse_drag(
                dx,
                dy,
                max_step=max_step,
                step_ms=step_ms,
                pre_hold_ms=pre_hold_ms,
                post_hold_ms=post_hold_ms,
            ),
            timeout_s=timeout_s,
        )

    def usb_mouse_button(self, buttons: int, timeout_s: float = 2.0) -> UsbMouseResult:
        return self._usb_mouse_cmd(pack_usb_mouse_button(buttons), timeout_s=timeout_s)

    def usb_key_combo(
        self,
        modifier: int = 0,
        keycodes: tuple[int, ...] | list[int] = (),
        *,
        hold_ms: int = 0,
        timeout_s: float = 5.0,
    ) -> UsbWakeResult:
        done = self._send_ack_done(
            MsgType.USB_KEY_COMBO,
            pack_usb_key_combo(modifier=modifier, keycodes=keycodes, hold_ms=hold_ms),
            timeout_s=timeout_s,
        )
        return self._decode_usb_wake_done(done)

    def send_key_seq(self, events: list[KeyEvent], timeout_s: float = 5.0) -> DoneReceipt:
        payload = pack_key_seq_payload(events)
        seq = self._next_seq()
        ack_fut: Future[AckReceipt] = Future()
        done_fut: Future[DoneReceipt] = Future()
        with self._state_lock:
            self._pending_ack[seq] = ack_fut
            self._pending_done[seq] = done_fut
        self._write_frame(MsgType.KEY_SEQ, seq, payload)
        try:
            ack_fut.result(timeout=1.5)
            return done_fut.result(timeout=timeout_s)
        except FutureTimeoutError as e:
            self._pending_ack.pop(seq, None)
            self._pending_done.pop(seq, None)
            raise DeviceError("ESP32 KEY_SEQ timeout") from e

    def ble_ctrl(self, op: BleOp, timeout_s: float = 2.0) -> BleState:
        seq = self._next_seq()
        fut: Future[AckReceipt] = Future()
        with self._state_lock:
            self._pending_ack[seq] = fut
        self._write_frame(MsgType.BLE_CTRL, seq, struct.pack("<B", int(op)))
        try:
            ack = fut.result(timeout=timeout_s)
            return BleState(ack.state)
        except FutureTimeoutError as e:
            self._pending_ack.pop(seq, None)
            raise DeviceError(f"ESP32 BLE_CTRL({op.name}) timeout") from e

    def abort(self, reason: int = 0, timeout_s: float = 2.0) -> DoneReceipt:
        self.stop_keepalive()
        seq = self._next_seq()
        fut: Future[DoneReceipt] = Future()
        with self._state_lock:
            self._pending_done[seq] = fut
        self._write_frame(MsgType.ABORT, seq, struct.pack("<B", reason & 0xFF))
        try:
            return fut.result(timeout=timeout_s)
        except FutureTimeoutError as e:
            self._pending_done.pop(seq, None)
            raise DeviceError("ESP32 ABORT timeout") from e
