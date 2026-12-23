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
from .protocol import BleOp, OsProfile, TouchEndMode, UsbAction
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

    p_key = sub.add_parser("key", help="Send BLE keyboard/consumer/sysctrl key (home/back/enter/wakeup/sleep/paste)")
    p_key.add_argument("name")

    p_wake = sub.add_parser("wake", help="Idempotent screen wake via USB HID (Android 0x83 / iOS Left Ctrl)")
    p_wake.add_argument("--ble", action="store_true", help="Use BLE HID 0x83 instead of USB HID")
    p_wake.add_argument("--keep-ble", action="store_true", help="Keep BLE connected after sending System Wake Up")

    sub.add_parser("sleep", help="Unidirectional screen sleep/lock via USB HID (Android 0x02 / iOS 0x019E)")

    p_prof = sub.add_parser("profile", help="Get or switch persistent USB OS profile (ANDROID=0x4001 / IOS=0x4002)")
    p_prof.add_argument("target", nargs="?", choices=["get", "android", "ios"], default="get")
    p_prof.add_argument("--no-wait", action="store_true", help="Return immediately without waiting for ESP32 reboot")

    p_act = sub.add_parser("action", help="Execute unified USB HID action (wake/sleep/home/back/vol_up/vol_down/menu)")
    p_act.add_argument("name", choices=["wake", "sleep", "home", "back", "vol_up", "vol_down", "power_menu", "menu"])

    p_mouse = sub.add_parser("mouse", help="iOS profile Boot Mouse primitives (reset/move/click/scroll/drag)")
    p_mouse.add_argument("op", choices=["reset", "move", "click", "scroll", "drag"])
    p_mouse.add_argument("--dx", type=int, default=0)
    p_mouse.add_argument("--dy", type=int, default=0)
    p_mouse.add_argument("--max-step", type=int, default=5)
    p_mouse.add_argument("--step-ms", type=int, default=8)
    p_mouse.add_argument("--buttons", type=int, default=1)
    p_mouse.add_argument("--hold-ms", type=int, default=0)
    p_mouse.add_argument("--count", type=int, default=1)
    p_mouse.add_argument("--vertical", type=int, default=0)
    p_mouse.add_argument("--horizontal", type=int, default=0)

    p_combo = sub.add_parser("key-combo", help="iOS profile Boot Keyboard combo (e.g. --mod 0x08 --key 0x0B for Cmd+H)")
    p_combo.add_argument("--mod", type=lambda s: int(s, 0), default=0)
    p_combo.add_argument("--key", type=lambda s: int(s, 0), action="append", default=[])
    p_combo.add_argument("--hold-ms", type=int, default=0)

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
                prof_info = None
                try:
                    prof_info = link.get_profile()
                except Exception:
                    pass
                report["esp32_hello"] = {
                    "fw_version": hello.fw_version,
                    "os_profile": hello.os_profile.name,
                    "persona_id": hello.persona_id,
                    "max_contacts": hello.max_contacts,
                    "ring_cap": hello.ring_cap,
                    "usb_mounted": hello.usb_mounted,
                    "ble_state": hello.ble_state.name,
                }
                report["esp32_status"] = {
                    "os_profile": st.os_profile.name,
                    "usb_mounted": st.usb_mounted,
                    "usb_suspended": st.usb_suspended,
                    "remote_wakeup_en": st.remote_wakeup_en,
                    "ble_state": st.ble_state.name,
                    "player_state": st.player_state.name,
                    "active_contacts": st.active_contacts,
                    "free_frames": st.free_frames,
                    "uptime_ms": st.uptime_ms,
                }
                if prof_info is not None:
                    report["esp32_profile"] = {
                        "profile": prof_info.profile.name,
                        "vid": f"0x{prof_info.vid:04X}",
                        "pid": f"0x{prof_info.pid:04X}",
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

        if args.cmd == "wake":
            if not args.ble:
                res = link.usb_wake()
                d = asdict(res)
                d["rc"] = res.rc.name
                d["transport"] = "usb_hid"
                d["usage"] = "0x83 (Array 0x03)"
                print(json.dumps(d, indent=2))
                return 0 if res.ok else 1
            st0 = link.status()
            was_conn = st0.ble_state.name in ("CONNECTED", "ENCRYPTED")
            if not was_conn:
                link.ble_ctrl(BleOp.CONNECT)
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    if link.status().ble_state.name in ("CONNECTED", "ENCRYPTED"):
                        break
                    time.sleep(0.15)
            evs = kin.build_single_key("system_wake_up")
            done = link.send_key_seq(evs)
            if not args.keep_ble and not was_conn:
                time.sleep(0.15)
                link.ble_ctrl(BleOp.DISCONNECT)
            print(json.dumps({"transport": "ble_hid", "usage": "0x83", "was_ble_connected": was_conn, "done": asdict(done)}, indent=2))
            return 0

        if args.cmd == "sleep":
            res = link.usb_sleep()
            d = asdict(res)
            d["rc"] = res.rc.name
            d["action"] = "SLEEP"
            print(json.dumps(d, indent=2))
            return 0 if res.ok else 1

        if args.cmd == "profile":
            if args.target == "get":
                info = link.get_profile()
            else:
                tgt = OsProfile.IOS if args.target == "ios" else OsProfile.ANDROID
                info = link.set_profile(tgt, wait_reboot=not args.no_wait)
            print(
                json.dumps(
                    {
                        "profile": info.profile.name,
                        "vid": f"0x{info.vid:04X}",
                        "pid": f"0x{info.pid:04X}",
                        "usb_mounted": info.usb_mounted,
                        "usb_suspended": info.usb_suspended,
                        "remote_wakeup_en": info.remote_wakeup_en,
                        "changed": info.changed,
                        "rebooting": info.rebooting,
                    },
                    indent=2,
                )
            )
            return 0

        if args.cmd == "action":
            act_map = {
                "wake": UsbAction.WAKE,
                "sleep": UsbAction.SLEEP,
                "home": UsbAction.HOME,
                "back": UsbAction.BACK,
                "vol_up": UsbAction.VOL_UP,
                "vol_down": UsbAction.VOL_DOWN,
                "power_menu": UsbAction.POWER_MENU,
                "menu": UsbAction.MENU,
            }
            res = link.usb_action(act_map[args.name])
            d = asdict(res)
            d["rc"] = res.rc.name
            d["action"] = args.name.upper()
            print(json.dumps(d, indent=2))
            return 0 if res.ok else 1

        if args.cmd == "mouse":
            if args.op == "reset":
                res = link.usb_mouse_reset(step_ms=args.step_ms)
            elif args.op == "move":
                res = link.usb_mouse_move(args.dx, args.dy, max_step=args.max_step, step_ms=args.step_ms, buttons=0)
            elif args.op == "click":
                res = link.usb_mouse_click(buttons=args.buttons, hold_ms=args.hold_ms, count=args.count)
            elif args.op == "scroll":
                res = link.usb_mouse_scroll(vertical=args.vertical, horizontal=args.horizontal, step_ms=max(8, args.step_ms))
            else:
                res = link.usb_mouse_drag(args.dx, args.dy, max_step=args.max_step, step_ms=args.step_ms)
            d = asdict(res)
            d["rc"] = res.rc.name
            d["op"] = args.op.upper()
            print(json.dumps(d, indent=2))
            return 0 if res.ok else 1

        if args.cmd == "key-combo":
            res = link.usb_key_combo(modifier=args.mod, keycodes=args.key, hold_ms=args.hold_ms)
            d = asdict(res)
            d["rc"] = res.rc.name
            print(json.dumps(d, indent=2))
            return 0 if res.ok else 1

        if args.cmd == "abort":
            done = link.abort()
            print(json.dumps({"abort_done": asdict(done)}, indent=2))
            return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
