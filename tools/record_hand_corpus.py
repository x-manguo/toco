#!/usr/bin/env python3
"""Guided real-hand touch corpus recorder for Pixel 8a (`goodix_ts0` -> `data/hand_corpus.jsonl`).

Streams live `adb shell getevent -lt /dev/input/eventX`, auto-segments & auto-classifies each
gesture as soon as your finger lifts, appends incrementally to `data/hand_corpus.jsonl` (gitignored),
and prints a live bucket progress table. Press Ctrl+C anytime to finish safely.
"""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
import signal
import subprocess
import sys

# Allow direct execution via `.venv/bin/python tools/record_hand_corpus.py`
REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from toco.devices.hardware.corpus import GetEventStreamParser, HandCorpus

TARGETS: dict[str, int] = {
    "tap": 35,
    "long_press": 8,
    "swipe_short": 16,
    "swipe_medium": 24,
    "swipe_long": 16,
    "swipe_hesitate": 8,
    "pinch": 6,
}


def detect_adb_serial() -> str:
    out = subprocess.check_output(["adb", "devices"], text=True)
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device" and not parts[0].startswith("("):
            return parts[0]
    raise RuntimeError("No active ADB device found. Ensure wireless ADB is connected.")


def detect_touch_event_node(serial: str) -> str:
    out = subprocess.check_output(["adb", "-s", serial, "shell", "dumpsys", "input"], text=True)
    in_goodix = False
    for line in out.splitlines():
        if "goodix_ts" in line or "fts" in line or "synaptics" in line:
            in_goodix = True
        elif in_goodix and "Path:" in line:
            return line.split("Path:", 1)[1].strip()
    return "/dev/input/event2"


def format_progress(bucket_counts: Counter[str], dir_counts: Counter[str]) -> str:
    parts = [f"{k}:{bucket_counts[k]}/{tgt}" for k, tgt in TARGETS.items()]
    dirs = f"方向[上:{dir_counts['up']} 下:{dir_counts['down']} 左:{dir_counts['left']} 右:{dir_counts['right']}]"
    return " | ".join(parts) + f"  ||  {dirs}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Record real human touch gestures into Toco HandCorpus")
    parser.add_argument("--serial", default=None, help="Explicit ADB serial (auto-detected if omitted)")
    parser.add_argument("--event-node", default=None, help="Touchscreen /dev/input/eventX node")
    parser.add_argument(
        "--out",
        default=str(REPO_ROOT / "data" / "hand_corpus.jsonl"),
        help="Output JSONL corpus path (default: toco/data/hand_corpus.jsonl)",
    )
    parser.add_argument("--max-samples", type=int, default=0, help="Auto-stop after N new samples (0=until Ctrl+C)")
    args = parser.parse_args()

    serial = args.serial or detect_adb_serial()
    ev_node = args.event_node or detect_touch_event_node(serial)
    out_path = Path(args.out).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    existing = HandCorpus.load_jsonl(out_path)
    bucket_counts: Counter[str] = Counter(s.bucket for s in existing.samples)
    dir_counts: Counter[str] = Counter(s.direction for s in existing.samples if s.bucket.startswith("swipe"))

    print(f"=== Toco 真人手指触控语料采集器 ===")
    print(f"设备: {serial} | 触控节点: {ev_node}")
    print(f"输出: {out_path} (已有 {len(existing.samples)} 条样本，自动追加保存)")
    print(f"当前进度: {format_progress(bucket_counts, dir_counts)}")
    print("直接用真手指在 Pixel 8a 屏幕上自然点按、长按、上下左右短/中/长滑、犹豫回拉、双指缩放即可。")
    print("随时按 Ctrl+C 安全结束。\n", flush=True)

    proc = subprocess.Popen(
        ["adb", "-s", serial, "shell", "getevent", "-lt", ev_node],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    stop_flag = False

    def _handle_sigint(signum, frame):
        nonlocal stop_flag
        stop_flag = True
        try:
            proc.terminate()
        except Exception:
            pass

    signal.signal(signal.SIGINT, _handle_sigint)
    signal.signal(signal.SIGTERM, _handle_sigint)

    parser_stream = GetEventStreamParser()
    added = 0
    assert proc.stdout is not None
    with out_path.open("a", encoding="utf-8") as fh:
        for line in proc.stdout:
            if stop_flag:
                break
            sample = parser_stream.feed_line(line)
            if sample is None:
                continue
            fh.write(sample.to_json() + "\n")
            fh.flush()
            added += 1
            bucket_counts[sample.bucket] += 1
            if sample.bucket.startswith("swipe"):
                dir_counts[sample.direction] += 1
            print(
                f"[+{added:03d}] {sample.bucket:14s} dir={sample.direction:9s} "
                f"dur={sample.duration_ms:5.0f}ms dist={sample.distance_px:5.0f}px pts={len(sample.points):3d} "
                f"-> {format_progress(bucket_counts, dir_counts)}",
                flush=True,
            )
            if args.max_samples > 0 and added >= args.max_samples:
                break

    try:
        proc.terminate()
        proc.wait(timeout=2)
    except Exception:
        pass

    print(f"\n采集结束！本次新增 {added} 条，总计 {sum(bucket_counts.values())} 条样本。")
    print(f"最终分布: {format_progress(bucket_counts, dir_counts)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
