"""Toco CLI for diagnostics, non-destructive observation, log inspection, and HTML report export."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from toco.config import TocoSettings
from toco.core.types import TocoError
from toco.runtime.controller import TocoRuntime
from toco.storage.db import RunStore
from toco.storage.html_report import export_session_html_report
from toco.storage.media import MediaStore


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="toco", description="Toco Mobile GUI Agent CLI (v5.3)")
    p.add_argument("--serial", default=None, help="Explicit ADB device serial")
    p.add_argument("--data-dir", default=None, help="Override runtime data directory")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doctor", help="Run non-destructive environment & device health checks")
    d.add_argument("--probe-gemini", action="store_true", help="Also run a live Gemini Decision API ping")

    o = sub.add_parser("observe", help="Capture one validated screenshot and record a RunRecord")
    o.add_argument("--export-html", default=None, help="Optional path to export offline HTML trace report")

    ins = sub.add_parser("inspect", help="Inspect RunRecord tree from SQLite WAL store (does not create a new session)")
    ins.add_argument("run_id", nargs="?", default="latest", help="Target run_id or 'latest'")
    ins.add_argument("--mode", choices=("children", "detail"), default="children")
    ins.add_argument("--only-abnormal", action="store_true")

    rep = sub.add_parser("export-report", help="Export offline collapsible HTML trace report")
    rep.add_argument("--session-id", default=None, help="Session ID (defaults to latest session)")
    rep.add_argument("--output", required=True, help="Output HTML file path")

    br = sub.add_parser("bridge", help="Manage LAN Clipboard Bridge service on the phone")
    br.add_argument("action", choices=("status", "start", "stop", "sync-token"))
    br.add_argument("--no-back", action="store_true", help="Do not press Back after starting BridgeActivity")

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = TocoSettings(
        adb_serial=args.serial,
        data_dir=Path(args.data_dir) if args.data_dir else None,
    )

    # Read-only DB inspection commands never create a dummy session
    if args.cmd == "inspect":
        store = RunStore(settings.db_path)
        try:
            payload = store.inspect_run(args.run_id, mode=args.mode, only_abnormal=args.only_abnormal)
            print(json.dumps({"ok": True, **payload}, ensure_ascii=False, indent=2))
            return 0
        except TocoError as exc:
            print(json.dumps({"ok": False, "error_code": exc.error_code, "error": str(exc)}, ensure_ascii=False, indent=2))
            return 1
        finally:
            store.close()

    if args.cmd == "export-report":
        store = RunStore(settings.db_path)
        media = MediaStore(settings.media_dir)
        try:
            sid = args.session_id
            if sid is None:
                latest = store.get_latest_session()
                if latest is None:
                    print(json.dumps({"ok": False, "error": "No sessions found"}, ensure_ascii=False, indent=2))
                    return 1
                sid = latest["session_id"]
            out = export_session_html_report(store, media, Path(args.output), session_id=sid)
            print(json.dumps({"ok": True, "session_id": sid, "output": str(out)}, ensure_ascii=False, indent=2))
            return 0
        finally:
            store.close()

    rt = TocoRuntime(settings, session_title=f"cli_{args.cmd}")
    try:
        if args.cmd == "doctor":
            rep = rt.doctor(probe_gemini=args.probe_gemini)
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0 if rep["ok"] else 1

        if args.cmd == "observe":
            env = rt.readonly.observe()
            payload = env.model_dump(exclude_none=True)
            if args.export_html and env.ok:
                out = rt.export_report(Path(args.export_html))
                payload["html_report"] = str(out)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if env.ok else 1

        if args.cmd == "bridge":
            try:
                if args.action == "status":
                    bh = rt.driver.bridge_health()
                    print(json.dumps(bh, ensure_ascii=False, indent=2))
                    return 0 if bh.get("ok") else 1
                if args.action == "start":
                    res = rt.driver.start_bridge(return_to_previous=not args.no_back)  # type: ignore[call-arg]
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                    return 0 if res.get("health", {}).get("ok") else 1
                if args.action == "stop":
                    rt.driver.stop_bridge()
                    print(json.dumps({"ok": True, "stopped": True}, ensure_ascii=False, indent=2))
                    return 0
                if args.action == "sync-token":
                    dest = settings.repo_root / ".private" / "bridge_token"
                    saved = rt.driver.sync_bridge_token(dest)
                    print(json.dumps({"ok": True, "saved_to": str(saved), "mode": "0600"}, ensure_ascii=False, indent=2))
                    return 0
            except TocoError as exc:
                print(json.dumps({"ok": False, "error_code": exc.error_code, "error": str(exc)}, ensure_ascii=False, indent=2))
                return 1

        return 2
    finally:
        rt.close()


if __name__ == "__main__":
    sys.exit(main())
