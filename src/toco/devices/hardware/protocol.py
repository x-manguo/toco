"""Toco Wire Protocol v1 — COBS + CRC16-CCITT binary framing.

Byte-for-byte compatible with `firmware/main/wire_proto.h` / `wire_proto.c`.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import struct


WIRE_VER = 0x01
WIRE_HDR_LEN = 6
WIRE_CRC_LEN = 2
WIRE_MAX_PAYLOAD = 1024
TOUCH_LOGICAL_MAX_X = 10800
TOUCH_LOGICAL_MAX_Y = 10800
TOUCH_MAX_CONTACTS = 5


class MsgType(IntEnum):
    HELLO = 0x01
    STATUS = 0x02
    GET_PROFILE = 0x03
    SET_PROFILE = 0x04
    TOUCH_STREAM = 0x10
    TOUCH_KEEPALIVE = 0x11
    USB_WAKE = 0x12
    USB_ACTION = 0x13
    USB_MOUSE = 0x14
    USB_KEY_COMBO = 0x15
    KEY_SEQ = 0x20
    BLE_CTRL = 0x21
    ABORT = 0x30

    ACK = 0x80
    HELLO_ACK = 0x81
    STATUS_RSP = 0x82
    PROFILE_RSP = 0x83
    DONE = 0x88
    ERR = 0x8E
    EVENT = 0x8F


class OsProfile(IntEnum):
    ANDROID = 0
    IOS = 1


class UsbAction(IntEnum):
    WAKE = 1
    SLEEP = 2
    HOME = 3
    BACK = 4
    VOL_UP = 5
    VOL_DOWN = 6
    POWER_MENU = 7
    MENU = 8


class MouseOp(IntEnum):
    RESET = 1
    MOVE = 2
    CLICK = 3
    SCROLL = 4
    DRAG = 5
    BUTTON = 6


class ErrCode(IntEnum):
    CRC_BAD = 1
    BAD_FORMAT = 2
    QUEUE_FULL = 3
    USB_NOT_MOUNTED = 4
    BLE_NOT_CONNECTED = 5
    INVALID_STATE = 6
    UNSUPPORTED = 7


class EventCode(IntEnum):
    BOOT_READY = 1
    WATCHDOG_RELEASED = 2
    USB_MOUNTED = 3
    USB_UNMOUNTED = 4
    BLE_CONNECTED = 5
    BLE_DISCONNECTED = 6
    USB_SUSPENDED = 7
    USB_RESUMED = 8


class UsbWakeRc(IntEnum):
    OK = 0
    USB_NOT_MOUNTED = 1
    RESUME_TIMEOUT = 2
    HID_BUSY = 3
    REPORT_FAILED = 4
    UNSUPPORTED = 5
    ABORTED = 6


USB_WAKE_FLAG_WAS_SUSPENDED = 1 << 0
USB_WAKE_FLAG_REMOTE_WAKEUP_EN = 1 << 1
USB_WAKE_FLAG_RESUME_SENT = 1 << 2
USB_WAKE_FLAG_RESUMED_OK = 1 << 3
USB_WAKE_FLAG_PRESS_OK = 1 << 4
USB_WAKE_FLAG_RELEASE_OK = 1 << 5
USB_WAKE_FLAG_USB_MOUNTED = 1 << 6


class TouchEndMode(IntEnum):
    CONTINUE = 0x00
    RELEASE = 0x01
    HOLD = 0x02


class PlayerState(IntEnum):
    IDLE = 0
    PLAYING = 1
    HOLDING = 2
    FAULT_RELEASING = 3


class BleState(IntEnum):
    DISABLED = 0
    IDLE = 1
    ADVERTISING = 2
    CONNECTED = 3
    ENCRYPTED = 4


class BleOp(IntEnum):
    STATUS = 0
    CONNECT = 1
    DISCONNECT = 2
    PAIRING = 3
    CLEAR_BONDS = 4


class KeyKind(IntEnum):
    KEYBOARD = 1
    CONSUMER = 2
    SYSCTRL = 3


@dataclass(slots=True)
class TouchContact:
    contact_id: int
    x: int
    y: int
    tip: bool = True
    in_range: bool = True
    pressure: int = 128
    width: int = 60
    height: int = 68

    def pack(self) -> bytes:
        flags = (0x01 if self.tip else 0x00) | (0x02 if self.in_range else 0x00)
        x_c = max(0, min(TOUCH_LOGICAL_MAX_X, int(round(self.x))))
        y_c = max(0, min(TOUCH_LOGICAL_MAX_Y, int(round(self.y))))
        p_c = max(0, min(255, int(round(self.pressure))))
        w_c = max(0, min(255, int(round(self.width))))
        h_c = max(0, min(255, int(round(self.height))))
        return struct.pack(
            "<BBHHBBB",
            flags,
            self.contact_id & 0xFF,
            x_c,
            y_c,
            p_c,
            w_c,
            h_c,
        )


@dataclass(slots=True)
class TouchFrame:
    dt_ms: int
    contacts: list[TouchContact]

    def pack(self) -> bytes:
        if len(self.contacts) > TOUCH_MAX_CONTACTS:
            raise ValueError(f"At most {TOUCH_MAX_CONTACTS} contacts per frame, got {len(self.contacts)}")
        dt = max(0, min(500, int(round(self.dt_ms))))
        parts = [struct.pack("<HB", dt, len(self.contacts))]
        for c in self.contacts:
            parts.append(c.pack())
        return b"".join(parts)


@dataclass(slots=True)
class KeyEvent:
    dt_ms: int
    kind: KeyKind
    report: bytes  # 8 bytes for KEYBOARD, 2 bytes (padded to 8) for CONSUMER

    def pack(self) -> bytes:
        dt = max(0, min(1000, int(round(self.dt_ms))))
        rep = self.report[:8].ljust(8, b"\x00")
        return struct.pack("<HB", dt, int(self.kind)) + rep


def crc16_ccitt(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def cobs_encode(data: bytes) -> bytes:
    out = bytearray()
    code_idx = 0
    out.append(0)
    code = 1
    for b in data:
        if b == 0:
            out[code_idx] = code
            code_idx = len(out)
            out.append(0)
            code = 1
        else:
            out.append(b)
            code += 1
            if code == 0xFF:
                out[code_idx] = code
                code_idx = len(out)
                out.append(0)
                code = 1
    out[code_idx] = code
    return bytes(out)


def cobs_decode(data: bytes) -> bytes:
    if not data:
        raise ValueError("Empty COBS frame")
    out = bytearray()
    idx = 0
    n = len(data)
    while idx < n:
        code = data[idx]
        if code == 0 or idx + code > n + 1:
            raise ValueError("Invalid COBS code byte")
        idx += 1
        end = idx + code - 1
        if end > n:
            raise ValueError("Truncated COBS block")
        out.extend(data[idx:end])
        idx = end
        if code < 0xFF and idx < n:
            out.append(0)
    return bytes(out)


def pack_wire_frame(msg_type: int, seq: int, payload: bytes = b"") -> bytes:
    if len(payload) > WIRE_MAX_PAYLOAD:
        raise ValueError(f"Payload length {len(payload)} exceeds {WIRE_MAX_PAYLOAD}")
    hdr = struct.pack("<BBHH", WIRE_VER, int(msg_type) & 0xFF, seq & 0xFFFF, len(payload))
    body = hdr + payload
    crc = crc16_ccitt(body)
    raw = body + struct.pack("<H", crc)
    return cobs_encode(raw) + b"\x00"


def unpack_wire_frame(cobs_frame: bytes) -> tuple[int, int, bytes]:
    """Decode one COBS frame (without trailing 0x00) -> (msg_type, seq, payload)."""
    raw = cobs_decode(cobs_frame)
    if len(raw) < WIRE_HDR_LEN + WIRE_CRC_LEN:
        raise ValueError(f"Frame too short ({len(raw)} bytes)")
    ver, msg_type, seq, plen = struct.unpack("<BBHH", raw[:WIRE_HDR_LEN])
    if ver != WIRE_VER:
        raise ValueError(f"Unsupported wire version {ver}")
    if len(raw) != WIRE_HDR_LEN + plen + WIRE_CRC_LEN:
        raise ValueError(f"Length mismatch: declared {plen}, actual {len(raw) - WIRE_HDR_LEN - WIRE_CRC_LEN}")
    got_crc = struct.unpack("<H", raw[WIRE_HDR_LEN + plen :])[0]
    exp_crc = crc16_ccitt(raw[: WIRE_HDR_LEN + plen])
    if got_crc != exp_crc:
        raise ValueError(f"CRC mismatch: got 0x{got_crc:04X}, expected 0x{exp_crc:04X}")
    return msg_type, seq, raw[WIRE_HDR_LEN : WIRE_HDR_LEN + plen]


def pack_touch_stream_chunks(
    frames: list[TouchFrame],
    *,
    end_mode: TouchEndMode,
    ttl_ms: int = 15000,
    max_payload: int = WIRE_MAX_PAYLOAD,
) -> list[tuple[TouchEndMode, bytes]]:
    """Split a long touch frame sequence into protocol-compliant <=1024B chunks."""
    if not frames:
        raise ValueError("frames must be non-empty")
    chunks: list[list[bytes]] = []
    cur: list[bytes] = []
    cur_bytes = 4  # header: end_mode(1) + ttl_ms(2) + frame_count(1)
    for frame in frames:
        packed = frame.pack()
        if cur and (cur_bytes + len(packed) > max_payload or len(cur) >= 250):
            chunks.append(cur)
            cur = []
            cur_bytes = 4
        cur.append(packed)
        cur_bytes += len(packed)
    if cur:
        chunks.append(cur)

    ttl_clamped = max(1000, min(30000, int(ttl_ms)))
    result: list[tuple[TouchEndMode, bytes]] = []
    for idx, ch in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        mode = end_mode if is_last else TouchEndMode.CONTINUE
        hdr = struct.pack("<BHB", int(mode), ttl_clamped, len(ch))
        result.append((mode, hdr + b"".join(ch)))
    return result


def pack_key_seq_payload(events: list[KeyEvent]) -> bytes:
    if not events or len(events) > 32:
        raise ValueError(f"Key sequence must contain 1..32 events, got {len(events)}")
    return struct.pack("<B", len(events)) + b"".join(ev.pack() for ev in events)


def pack_usb_mouse_reset(frames: int = 18, step_ms: int = 8) -> bytes:
    return struct.pack(
        "<BBB",
        int(MouseOp.RESET),
        max(10, min(30, int(frames))),
        max(4, min(20, int(step_ms))),
    )


def pack_usb_mouse_move(
    dx: int,
    dy: int,
    *,
    max_step: int = 5,
    step_ms: int = 8,
    buttons: int = 0,
) -> bytes:
    return struct.pack(
        "<BhhBBB",
        int(MouseOp.MOVE),
        max(-32768, min(32767, int(dx))),
        max(-32768, min(32767, int(dy))),
        max(1, min(12, int(max_step))),
        max(4, min(25, int(step_ms))),
        int(buttons) & 0x1F,
    )


def pack_usb_mouse_click(buttons: int = 1, *, hold_ms: int = 0, count: int = 1) -> bytes:
    return struct.pack(
        "<BBHB",
        int(MouseOp.CLICK),
        int(buttons) & 0x1F,
        max(0, min(5000, int(hold_ms))),
        max(1, min(3, int(count))),
    )


def pack_usb_mouse_scroll(vertical: int = 0, horizontal: int = 0, *, step_ms: int = 16) -> bytes:
    return struct.pack(
        "<BhhB",
        int(MouseOp.SCROLL),
        max(-32768, min(32767, int(vertical))),
        max(-32768, min(32767, int(horizontal))),
        max(8, min(100, int(step_ms))),
    )


def pack_usb_mouse_drag(
    dx: int,
    dy: int,
    *,
    max_step: int = 5,
    step_ms: int = 8,
    pre_hold_ms: int = 65,
    post_hold_ms: int = 55,
) -> bytes:
    return struct.pack(
        "<BhhBBHH",
        int(MouseOp.DRAG),
        max(-32768, min(32767, int(dx))),
        max(-32768, min(32767, int(dy))),
        max(1, min(12, int(max_step))),
        max(4, min(25, int(step_ms))),
        max(0, min(5000, int(pre_hold_ms))),
        max(0, min(5000, int(post_hold_ms))),
    )


def pack_usb_mouse_button(buttons: int) -> bytes:
    return struct.pack("<BB", int(MouseOp.BUTTON), int(buttons) & 0x1F)


def pack_usb_key_combo(modifier: int = 0, keycodes: tuple[int, ...] | list[int] = (), *, hold_ms: int = 0) -> bytes:
    ks = [int(k) & 0xFF for k in list(keycodes)[:6]]
    while len(ks) < 6:
        ks.append(0)
    return struct.pack(
        "<B6BH",
        int(modifier) & 0xFF,
        ks[0],
        ks[1],
        ks[2],
        ks[3],
        ks[4],
        ks[5],
        max(0, min(5000, int(hold_ms))),
    )
