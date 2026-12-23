"""Unit tests for Toco Wire Protocol v1, CoordinateMapper, KinematicsEngine, and Persona generator."""
from __future__ import annotations

from pathlib import Path
import struct

import pytest
import yaml

from toco.devices.hardware.calibration import CalibrationProfile, CoordinateMapper
from toco.devices.hardware.kinematics import HID_MOD_LCTRL, KinematicsEngine
from toco.devices.hardware.protocol import (
    KeyKind,
    MsgType,
    TouchContact,
    TouchEndMode,
    TouchFrame,
    cobs_decode,
    cobs_encode,
    crc16_ccitt,
    pack_key_seq_payload,
    pack_touch_stream_chunks,
    pack_wire_frame,
    unpack_wire_frame,
)


def test_crc16_ccitt_standard_vector() -> None:
    assert crc16_ccitt(b"123456789") == 0x29B1


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\x00",
        b"\x00\x00\x00",
        b"\x11\x22\x33\x44",
        b"\x11\x00\x22\x00\x33",
        bytes(range(1, 256)) + b"\x00" + bytes(range(1, 200)),
    ],
)
def test_cobs_roundtrip_and_zero_free(raw: bytes) -> None:
    enc = cobs_encode(raw)
    assert b"\x00" not in enc
    assert cobs_decode(enc) == raw


def test_wire_frame_pack_unpack_and_crc_detection() -> None:
    payload = b"\x01\x00\x02\x00\xFF\xFE\x00"
    framed = pack_wire_frame(MsgType.TOUCH_STREAM, 0x1234, payload)
    assert framed.endswith(b"\x00")
    assert b"\x00" not in framed[:-1]

    mtype, seq, out = unpack_wire_frame(framed[:-1])
    assert mtype == MsgType.TOUCH_STREAM
    assert seq == 0x1234
    assert out == payload

    # Flip 1 bit -> must fail CRC or COBS validation
    corrupted = bytearray(framed[:-1])
    corrupted[3] ^= 0x01
    with pytest.raises(ValueError):
        unpack_wire_frame(bytes(corrupted))


def test_touch_stream_chunking_large_swipe() -> None:
    kin = KinematicsEngine(frame_dt_ms=5, seed=42)
    # 1200ms swipe -> ~241 frames (~2.9KB), must split into >=3 chunks <= 1024B
    frames = kin.build_swipe(4500, 8000, 6000, 2000, duration_ms=1200, hesitate=True)
    assert len(frames) > 200
    # Final frame must have tip=False so Linux hid-multitouch lifts cleanly
    assert frames[-1].contacts[0].tip is False
    assert frames[-1].contacts[0].in_range is False

    chunks = pack_touch_stream_chunks(frames, end_mode=TouchEndMode.RELEASE, ttl_ms=15000)
    assert len(chunks) >= 3
    for idx, (mode, payload) in enumerate(chunks):
        assert len(payload) <= 1024
        if idx < len(chunks) - 1:
            assert mode == TouchEndMode.CONTINUE
        else:
            assert mode == TouchEndMode.RELEASE


def test_streaming_touch_down_move_up_builders() -> None:
    kin = KinematicsEngine(frame_dt_ms=5, seed=7)
    down = kin.build_touch_down(5400, 5400)
    assert all(f.contacts[0].tip for f in down)
    assert down[0].contacts[0].pressure < down[-1].contacts[0].pressure

    move = kin.build_touch_move_path((5400, 5400), [(5400, 4200), (6100, 4200)], ms_per_segment=100)
    assert len(move) >= 20
    assert all(f.contacts[0].tip for f in move)

    up = kin.build_touch_up(6100, 4200)
    assert up[-1].contacts[0].tip is False
    assert up[-2].contacts[0].tip is True


def test_keyboard_paste_and_consumer_sequences() -> None:
    kin = KinematicsEngine(seed=1)
    paste = kin.build_paste()
    assert len(paste) == 4
    # Step 0: Ctrl down, Step 1: Ctrl+V, Step 2: Ctrl only, Step 3: all released
    assert paste[0].report[0] == HID_MOD_LCTRL and paste[0].report[2] == 0
    assert paste[1].report[0] == HID_MOD_LCTRL and paste[1].report[2] == 0x19
    assert paste[2].report[0] == HID_MOD_LCTRL and paste[2].report[2] == 0
    assert paste[3].report == b"\x00" * 8
    raw_payload = pack_key_seq_payload(paste)
    assert raw_payload[0] == 4
    assert len(raw_payload) == 1 + 4 * 11

    home = kin.build_single_key("home")
    assert len(home) == 2
    assert home[0].kind == KeyKind.CONSUMER
    assert struct.unpack("<H", home[0].report[:2])[0] == 0x0223


def test_coordinate_mapper_external_viewport_pixel8a() -> None:
    prof = CalibrationProfile.for_pixel8a_external()
    mapper = CoordinateMapper(prof)
    # Center of phone maps strictly to center of 10800x10800 HDMI canvas
    assert mapper.norm_to_hid(500, 500) == (5400, 5400)
    # Left/right phone edges map inside [717..1203] / 1920 * 10800
    lx, ly = mapper.norm_to_hid(0, 0)
    rx, ry = mapper.norm_to_hid(1000, 1000)
    assert 4030 <= lx <= 4036 and ly == 0
    assert 6764 <= rx <= 6770 and ry == 10800


def test_persona_generator_renders_valid_macros() -> None:
    import importlib.util

    fw_root = Path(__file__).resolve().parents[1] / "firmware"
    spec = importlib.util.spec_from_file_location("gen_persona", fw_root / "tools" / "gen_persona.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cfg = yaml.safe_load((fw_root / "personas" / "generic_open_hid.yaml").read_text(encoding="utf-8"))
    hdr = mod.render_header(cfg)
    assert "#define TOCO_USB_VID                 0x1209U" in hdr
    assert "#define TOCO_USB_PID                 0x70C0U" in hdr
    assert '#define TOCO_BLE_DEVICE_NAME         "Toco HID Keyboard"' in hdr
    assert "#define TOCO_BLE_COUNTRY_CODE        0x21U" in hdr


def test_settings_env_switches_to_hardware_driver(monkeypatch) -> None:
    from toco.config import TocoSettings

    monkeypatch.setenv("TOCO_DRIVER", "hardware")
    monkeypatch.setenv("TOCO_ESP32_PORT", "/dev/cu.usbmodemTEST")
    monkeypatch.setenv("TOCO_UVC_DEVICE_INDEX", "0")
    s = TocoSettings()
    assert s.driver == "hardware"
    assert s.esp32_port == "/dev/cu.usbmodemTEST"
    assert s.uvc_device_index == 0
    assert s.allow_ble_keyboard is False
    pub = s.to_public_dict()
    assert pub["driver"] == "hardware"
    assert pub["allow_ble_keyboard"] is False


def test_calibration_profile_roundtrip_with_3button_nav(tmp_path: Path) -> None:
    prof = CalibrationProfile.for_pixel8a_external()
    out = tmp_path / "calib.json"
    prof.save(out)
    loaded = CalibrationProfile.load(out)
    assert loaded.nav_back_norm == (254.6, 973.5)
    assert loaded.nav_home_norm == (498.6, 973.6)
    assert loaded.nav_recent_norm == (746.1, 973.6)


def test_hand_corpus_parse_classify_and_warp(tmp_path: Path) -> None:
    from toco.devices.hardware.corpus import GetEventStreamParser, HandCorpus

    # Synthesize realistic Pixel 8a goodix_ts0 getevent -lt streams: 1 tap + 1 upward swipe
    lines = [
        # Tap (80ms, 5 frames, subtle 4px micro-roll)
        "[  100.000000] EV_ABS       ABS_MT_TRACKING_ID   00000001",
        "[  100.000000] EV_ABS       ABS_MT_POSITION_X    000001f4",
        "[  100.000000] EV_ABS       ABS_MT_POSITION_Y    000004b0",
        "[  100.000000] EV_ABS       ABS_MT_PRESSURE      00000040",
        "[  100.000000] EV_ABS       ABS_MT_TOUCH_MAJOR   00000060",
        "[  100.000000] EV_ABS       ABS_MT_TOUCH_MINOR   00000050",
        "[  100.000000] EV_SYN       SYN_REPORT           00000000",
        "[  100.040000] EV_ABS       ABS_MT_POSITION_X    000001f6",
        "[  100.040000] EV_ABS       ABS_MT_PRESSURE      00000080",
        "[  100.040000] EV_ABS       ABS_MT_TOUCH_MAJOR   00000088",
        "[  100.040000] EV_SYN       SYN_REPORT           00000000",
        "[  100.080000] EV_ABS       ABS_MT_PRESSURE      00000030",
        "[  100.080000] EV_SYN       SYN_REPORT           00000000",
        "[  100.085000] EV_ABS       ABS_MT_TRACKING_ID   ffffffff",
        "[  100.085000] EV_SYN       SYN_REPORT           00000000",
    ]
    # Upward medium swipe (400px over 240ms with slight natural arc)
    for i in range(13):
        t = 101.0 + i * 0.020
        x = int(540 + 22 * (1.0 - abs(i - 6) / 6.0))
        y = int(1600 - i * 34)
        if i == 0:
            lines.append(f"[{t:12.6f}] EV_ABS       ABS_MT_TRACKING_ID   00000002")
        lines.extend(
            [
                f"[{t:12.6f}] EV_ABS       ABS_MT_POSITION_X    {x:08x}",
                f"[{t:12.6f}] EV_ABS       ABS_MT_POSITION_Y    {y:08x}",
                f"[{t:12.6f}] EV_ABS       ABS_MT_PRESSURE      00000078",
                f"[{t:12.6f}] EV_ABS       ABS_MT_TOUCH_MAJOR   00000080",
                f"[{t:12.6f}] EV_ABS       ABS_MT_TOUCH_MINOR   00000068",
                f"[{t:12.6f}] EV_SYN       SYN_REPORT           00000000",
            ]
        )
    lines.extend(
        [
            "[  101.250000] EV_ABS       ABS_MT_TRACKING_ID   ffffffff",
            "[  101.250000] EV_SYN       SYN_REPORT           00000000",
        ]
    )

    parser = GetEventStreamParser()
    samples = list(parser.parse_lines(lines))
    assert len(samples) == 2
    assert samples[0].bucket == "tap"
    assert samples[1].bucket == "swipe_medium"
    assert samples[1].direction == "up"

    jsonl = tmp_path / "hand_corpus.jsonl"
    jsonl.write_text("\n".join(s.to_json() for s in samples) + "\n", encoding="utf-8")
    corpus = HandCorpus.load_jsonl(jsonl, seed=7)
    assert corpus.counts() == {"swipe_medium": 1, "tap": 1}

    kin = KinematicsEngine(corpus=corpus, seed=7)
    tap_frames = kin.build_tap(5400, 5400)
    assert len(tap_frames) >= 8
    assert tap_frames[-1].contacts[0].tip is False

    # Warp the upward swipe onto a horizontal right swipe (tests 2D rotation + scaling)
    swipe_frames = kin.build_swipe(4500, 5000, 6200, 5000, duration_ms=300)
    assert len(swipe_frames) >= 50
    assert abs(swipe_frames[0].contacts[0].x - 4500) <= 5
    assert abs(swipe_frames[-2].contacts[0].x - 6200) <= 10
    assert swipe_frames[-1].contacts[0].tip is False

    # Velocity-aware selection distinguishes fast_fling (high lift-off speed) vs slow_drag (braked end)
    from toco.devices.hardware.corpus import HandGestureSample, RecordedPoint, compute_swipe_velocities

    fast_pts = [
        RecordedPoint(t_ms=i * 10.0, x_px=540.0, y_px=400.0 + (i / 10.0) ** 1.6 * 400.0, pressure=210, major_px=150, minor_px=120)
        for i in range(11)
    ]  # 100ms, 400px -> avg 4000 px/s, fast lift-off
    slow_pts = [
        RecordedPoint(t_ms=i * 50.0, x_px=540.0, y_px=400.0 + (1.0 - (1.0 - i / 12.0) ** 2.5) * 400.0, pressure=200, major_px=150, minor_px=120)
        for i in range(13)
    ]  # 600ms, 400px -> avg 667 px/s, braked lift-off
    s_fast = HandGestureSample(bucket="swipe_medium", direction="down", duration_ms=100.0, distance_px=400.0, points=fast_pts)
    s_slow = HandGestureSample(bucket="swipe_medium", direction="down", duration_ms=600.0, distance_px=400.0, points=slow_pts)
    assert compute_swipe_velocities(s_fast)[1] > 3000.0
    assert compute_swipe_velocities(s_slow)[1] < 400.0

    vel_corpus = HandCorpus([s_fast, s_slow], seed=1)
    f_fast = vel_corpus.warp_swipe(5400, 2000, 5400, 4500, duration_ms=140, speed_profile="fast_fling")
    f_slow = vel_corpus.warp_swipe(5400, 2000, 5400, 4500, duration_ms=650, speed_profile="slow_drag")
    assert f_fast is not None and f_slow is not None
    # Verify fast_fling has much larger final step delta than braked slow_drag
    fast_tail_dy = abs(f_fast[-2].contacts[0].y - f_fast[-6].contacts[0].y)
    slow_tail_dy = abs(f_slow[-2].contacts[0].y - f_slow[-6].contacts[0].y)
    assert fast_tail_dy > slow_tail_dy * 3

    # Verify 2-finger pinch fallback produces 2 concurrent contacts and lifts both
    pinch_frames = kin.build_pinch(5400, 5400, direction="pinch_out", duration_ms=300)
    assert len(pinch_frames) >= 50
    assert len(pinch_frames[0].contacts) == 2
    assert all(c.tip for c in pinch_frames[0].contacts)
    assert all(not c.tip for c in pinch_frames[-1].contacts)


def test_uvc_grabber_reconnects_after_hotplug(monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    from toco.devices.hardware import uvc_capture

    frame_ok = np.full((1080, 1920, 3), 42, dtype=np.uint8)
    opened_instances: list[object] = []

    class FakeCap:
        def __init__(self, fail_reads: bool) -> None:
            self.fail_reads = fail_reads
            self.released = False

        def isOpened(self) -> bool:
            return True

        def set(self, prop: int, val: float) -> bool:
            return True

        def read(self) -> tuple[bool, np.ndarray | None]:
            if self.fail_reads:
                return False, None
            return True, frame_ok

        def release(self) -> None:
            self.released = True

    def fake_video_capture(idx: int, backend: int) -> FakeCap:
        # First handle simulates stale pre-hotplug AVFoundation stream; second recovers.
        cap = FakeCap(fail_reads=(len(opened_instances) == 0))
        opened_instances.append(cap)
        return cap

    monkeypatch.setattr(uvc_capture.cv2, "VideoCapture", fake_video_capture)

    grabber = uvc_capture.UvcFrameGrabber(device_index=0)
    grabber.start()
    try:
        bgr = grabber.grab_raw_bgr(wait_fresh=True, timeout_s=2.0)
        assert bgr.shape == (1080, 1920, 3)
        assert int(bgr[0, 0, 0]) == 42
        assert len(opened_instances) >= 2
        assert opened_instances[0].released is True
    finally:
        grabber.stop()


def test_hardware_driver_stream_touch_contract(tmp_path: Path) -> None:
    from PIL import Image
    from toco.config import TocoSettings
    from toco.core.types import DeviceBusyError, DeviceError, Locator
    from toco.devices.hardware.driver import HardwareDriver
    from toco.devices.hardware.esp32_link import DoneReceipt, StatusInfo
    from toco.devices.hardware.protocol import BleState, PlayerState, TouchEndMode
    from toco.runtime.controller import TocoRuntime

    class FakeLink:
        port = "/dev/fake-esp32"

        def __init__(self) -> None:
            self.calls: list[tuple[str, object]] = []
            self.player_state = PlayerState.IDLE

        def open(self) -> None:
            pass

        def close(self) -> None:
            pass

        def status(self) -> StatusInfo:
            return StatusInfo(
                usb_mounted=True,
                ble_state=BleState.IDLE,
                player_state=self.player_state,
                active_contacts=1 if self.player_state == PlayerState.HOLDING else 0,
                free_frames=500,
                uptime_ms=1000,
            )

        def play_touch_frames(self, frames, *, end_mode=TouchEndMode.RELEASE, ttl_ms=15000, timeout_s=None) -> DoneReceipt:
            self.calls.append(("play", (end_mode, ttl_ms, len(frames))))
            self.player_state = PlayerState.HOLDING if end_mode == TouchEndMode.HOLD else PlayerState.IDLE
            return DoneReceipt(seq=1, elapsed_ms=25, frames_played=len(frames), final_state=int(self.player_state))

        def abort(self) -> DoneReceipt:
            self.calls.append(("abort", None))
            self.player_state = PlayerState.IDLE
            return DoneReceipt(seq=2, elapsed_ms=1, frames_played=0, final_state=int(PlayerState.IDLE))

    class FakeGrabber:
        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def grab_image(self, *, crop_content: bool = True, wait_fresh: bool = True) -> Image.Image:
            return Image.new("RGB", (486, 1080), (20, 20, 20))

    drv = HardwareDriver(esp32_port="/dev/fake-esp32", uvc_device_index=0)
    drv.link = FakeLink()  # type: ignore[assignment]
    drv.grabber = FakeGrabber()  # type: ignore[assignment]
    drv.open()

    # 1. Normal lifecycle: down -> move_path -> duplicate down rejected -> up via ActionTools
    tid = drv.touch_down(243, 540, ttl_ms=12000)
    active = drv.active_touch()
    assert active is not None
    assert active["touch_id"] == tid
    assert active["ttl_ms"] == 12000
    assert active["move_count"] == 0
    assert active["held_ms"] >= 0.0

    with pytest.raises(DeviceBusyError):
        drv.touch_down(100, 100)

    drv.touch_move_path(tid, [(260, 540), (300, 600)])
    assert drv.link.calls[-1][1][1] == 12000  # ttl_ms preserved on move
    active2 = drv.active_touch()
    assert active2 is not None and active2["move_count"] == 2

    settings = TocoSettings(data_dir=tmp_path, driver="hardware")
    rt = TocoRuntime(settings, driver=drv, session_title="hw_stream_test")
    tu_env = rt.actions.touch_up(tid, wait_after_s=0.0)
    assert tu_env.ok is True
    assert tu_env.data["touch_id"] == tid
    assert tu_env.data["move_count"] == 2
    assert tu_env.data["held_ms"] >= 0.0
    assert tu_env.data["action"] == "UP"
    assert "moves=2" in tu_env.summary

    # Releasing when no touch is active raises DeviceError cleanly
    with pytest.raises(DeviceError):
        drv.touch_up()

    # 2. Cancel path via ActionTools (touch_down + touch_up(cancel=True))
    td_env = rt.actions.touch_down(Locator(kind="coord", x=500, y=500), hold_wait_s=0.0, ttl_ms=9000)
    assert td_env.ok is True
    cancel_env = rt.actions.touch_up(td_env.data["touch_id"], cancel=True, wait_after_s=0.0)
    assert cancel_env.ok is True
    assert cancel_env.data["cancelled"] is True
    assert cancel_env.data["action"] == "CANCEL"
    assert cancel_env.data["touch_id"] == td_env.data["touch_id"]
    assert "已取消手指" in cancel_env.summary
