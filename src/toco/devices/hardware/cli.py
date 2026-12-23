"""Standalone hardware diagnostic CLI (`toco-hw`) for ESP32-S3 + MS2130 bring-up."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
import time

from .calibration import CalibrationProfile, CoordinateMapper
from .esp32_link import Esp32Link, discover_esp32_port
from .kinematics import KinematicsEngine
from .protocol import BleOp, TouchEndMode
from .uvc_capture import UvcFrameGrabber


def _open_link(port: str | None) -> Esp32Link:
    link = Esp32Link(port=port)
    link.open()
    return link


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="toco-hw", description="Toco ESP32-S3 + MS2130 hardware diagnostics")
    parser.add_argument("--port", default=None, help="ESP32 UART port (auto-discovered by default)")
    parser.add_argument("--calib", default=None, help="Path to hardware_calib.json")

    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", help="Check ESP32 UART handshake, USB mount, BLE state, and UVC capture")

    p_tap = sub.add_parser("tap", help="Send a humanized tap at normalized (x, y) in [0..1000]")
    p_tap.add_argument("x", type=float)
    p_tap.add_argument("y", type=float)
    p_tap.add_argument("--style", choices=["normal", "quick", "firm"], default="normal")

    p_swipe = sub.add_parser("swipe", help="Send a 200Hz humanized swipe between normalized coords")
    p_swipe.add_argument("x1", type=float)
    p_swipe.add_argument("y1", type=float)
    p_swipe.add_argument("x2", type=float)
    p_swipe.add_argument("y2", type=float)
    p_swipe.add_argument("--ms", type=int, default=420)
    p_swipe.add_argument("--hesitate", action="store_true")
    p_swipe.add_argument("--speed", choices=["slow_drag", "normal", "fast_fling", "auto"], default="slow_drag")

    p_pinch = sub.add_parser("pinch", help="Send a 2-finger pinch_out (zoom in) or pinch_in (zoom out)")
    p_pinch.add_argument("direction", choices=["out", "in"])
    p_pinch.add_argument("--x", type=float, default=500.0)
    p_pinch.add_argument("--y", type=float, default=500.0)
    p_pinch.add_argument("--scale", type=float, default=1.0)
    p_pinch.add_argument("--ms", type=int, default=None)

    p_drag = sub.add_parser("drag-demo", help="Test touch_down -> 1.5s hold micro-tremor -> move -> touch_up")
    p_drag.add_argument("--hold-s", type=float, default=1.5)

    p_ble = sub.add_parser("ble", help="Control BLE HID keyboard")
    p_ble.add_argument("action", choices=["status", "connect", "disconnect", "pairing", "clear"])

    p_key = sub.add_parser("key", help="Send BLE keyboard key or shortcut (home/back/enter/paste/select_all_delete)")
    p_key.add_argument("name")

    p_cap = sub.add_parser("capture", help="Capture a frame from MS2130 UVC card")
    p_cap.add_argument("--out", required=True)
    p_cap.add_argument("--raw", action="store_true", help="Save full 1920x1080 without cropping black bars")

    sub.add_parser("abort", help="Emergency stop: clear queue and release all contacts/keys")

    args = parser.parse_args(argv)
    profile = CalibrationProfile.load(Path(args.calib)) if args.calib else CalibrationProfile.for_pixel8a_external()
    mapper = CoordinateMapper(profile)
    kin = KinematicsEngine(
        hid_span_x=profile.hid_x_max - profile.hid_x_min,
        hid_span_y=profile.hid_y_max - profile.hid_y_min,
    )

    if args.cmd == "capture":
        with UvcFrameGrabber(profile=profile) as grab:
            res = grab.save_snapshot(Path(args.out), crop_content=not args.raw)
            print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "doctor":
        port = args.port or discover_esp32_port()
        report: dict[str, object] = {"esp32_port": port}
        if port:
            with _open_link(port) as link:
                hello = link.hello()
                st = link.status()
                report["esp32_hello"] = {
                    "fw_version": hello.fw_version,
                    "persona_id": hello.persona_id,
                    "max_contacts": hello.max_contacts,
                    "ring_cap": hello.ring_cap,
                    "usb_mounted": hello.usb_mounted,
                    "ble_state": hello.ble_state.name,
                }
                report["esp32_status"] = {
                    "usb_mounted": st.usb_mounted,
                    "ble_state": st.ble_state.name,
                    "player_state": st.player_state.name,
                    "active_contacts": st.active_contacts,
                    "free_frames": st.free_frames,
                    "uptime_ms": st.uptime_ms,
                }
        else:
            report["esp32_error"] = "no_serial_port_found"
        try:
            with UvcFrameGrabber(profile=profile) as grab:
                t0 = time.monotonic()
                img = grab.grab_image(crop_content=True, wait_fresh=True)
                report["uvc"] = {
                    "ok": True,
                    "cropped_size": [img.width, img.height],
                    "first_frame_ms": round((time.monotonic() - t0) * 1000.0, 2),
                }
        except Exception as exc:
            report["uvc"] = {"ok": False, "error": str(exc)}
        report["hand_corpus"] = (
            {"loaded": True, "total": len(kin.corpus.samples), "counts": kin.corpus.counts()}
            if kin.corpus is not None
            else {"loaded": False, "fallback": "minimum_jerk"}
        )
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    with _open_link(args.port) as link:
        if args.cmd == "tap":
            hx, hy = mapper.norm_to_hid(args.x, args.y)
            frames = kin.build_tap(hx, hy, style=args.style)
            done = link.play_touch_frames(frames, end_mode=TouchEndMode.RELEASE)
            print(json.dumps({"hid": [hx, hy], "frames_sent": len(frames), "done": asdict(done)}, indent=2))
            return 0

        if args.cmd == "swipe":
            hx1, hy1 = mapper.norm_to_hid(args.x1, args.y1)
            hx2, hy2 = mapper.norm_to_hid(args.x2, args.y2)
            frames = kin.build_swipe(
                hx1,
                hy1,
                hx2,
                hy2,
                duration_ms=args.ms,
                hesitate=args.hesitate,
                speed_profile=args.speed,
            )
            done = link.play_touch_frames(frames, end_mode=TouchEndMode.RELEASE)
            print(json.dumps({"from_hid": [hx1, hy1], "to_hid": [hx2, hy2], "speed": args.speed, "done": asdict(done)}, indent=2))
            return 0

        if args.cmd == "pinch":
            cx, cy = mapper.norm_to_hid(args.x, args.y)
            direction = "pinch_out" if args.direction == "out" else "pinch_in"
            frames = kin.build_pinch(cx, cy, direction=direction, span_scale=args.scale, duration_ms=args.ms)
            done = link.play_touch_frames(frames, end_mode=TouchEndMode.RELEASE)
            print(json.dumps({"center_hid": [cx, cy], "direction": direction, "frames_sent": len(frames), "done": asdict(done)}, indent=2))
            return 0

        if args.cmd == "drag-demo":
            p0 = mapper.norm_to_hid(500, 620)
            p1 = mapper.norm_to_hid(500, 480)
            p2 = mapper.norm_to_hid(680, 480)
            r_down = link.play_touch_frames(kin.build_touch_down(*p0), end_mode=TouchEndMode.HOLD)
            time.sleep(max(0.1, args.hold_s))
            st_hold = link.status()
            r_move = link.play_touch_frames(kin.build_touch_move_path(p0, [p1, p2]), end_mode=TouchEndMode.HOLD)
            time.sleep(0.25)
            r_up = link.play_touch_frames(kin.build_touch_up(*p2), end_mode=TouchEndMode.RELEASE)
            print(
                json.dumps(
                    {
                        "down": asdict(r_down),
                        "during_hold_state": st_hold.player_state.name,
                        "active_contacts_during_hold": st_hold.active_contacts,
                        "move": asdict(r_move),
                        "up": asdict(r_up),
                    },
                    indent=2,
                )
            )
            return 0

        if args.cmd == "ble":
            op_map = {
                "status": BleOp.STATUS,
                "connect": BleOp.CONNECT,
                "disconnect": BleOp.DISCONNECT,
                "pairing": BleOp.PAIRING,
                "clear": BleOp.CLEAR_BONDS,
            }
            state = link.ble_ctrl(op_map[args.action])
            print(json.dumps({"action": args.action, "ble_state": state.name}, indent=2))
            return 0

        if args.cmd == "key":
            name = args.name.strip().lower()
            if name == "paste":
                evs = kin.build_paste()
            elif name == "select_all_delete":
                evs = kin.build_select_all_and_delete()
            else:
                evs = kin.build_single_key(name)
            done = link.send_key_seq(evs)
            print(json.dumps({"key": name, "events": len(evs), "done": asdict(done)}, indent=2))
            return 0

        if args.cmd == "abort":
            done = link.abort()
            print(json.dumps({"abort_done": asdict(done)}, indent=2))
            return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
