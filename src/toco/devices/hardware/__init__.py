"""Hardware device driver stack (ESP32-S3 USB-HID + BLE-HID + UVC capture)."""
from .calibration import CalibrationProfile, CoordinateMapper
from .esp32_link import Esp32Link, HelloInfo, StatusInfo, DoneReceipt
from .kinematics import KinematicsEngine
from .protocol import (
    BleOp,
    BleState,
    ErrCode,
    EventCode,
    KeyEvent,
    MsgType,
    PlayerState,
    TouchContact,
    TouchEndMode,
    TouchFrame,
    cobs_decode,
    cobs_encode,
    crc16_ccitt,
    pack_wire_frame,
    unpack_wire_frame,
)

__all__ = [
    "BleOp",
    "BleState",
    "CalibrationProfile",
    "CoordinateMapper",
    "DoneReceipt",
    "ErrCode",
    "Esp32Link",
    "EventCode",
    "HelloInfo",
    "KeyEvent",
    "KinematicsEngine",
    "MsgType",
    "PlayerState",
    "StatusInfo",
    "TouchContact",
    "TouchEndMode",
    "TouchFrame",
    "cobs_decode",
    "cobs_encode",
    "crc16_ccitt",
    "pack_wire_frame",
    "unpack_wire_frame",
]
