"""Persistent lazy RapidOCR (PP-OCRv5_mobile) subprocess worker.

Protocol (line-delimited JSON over stdin/stdout):
  Request:  {"paths": ["/abs/a.png", ...], "upscale_threshold_px": 720, "upscale_factor": 2.0}
  Response: {"ok": true, "pages": [{"path": ..., "width": W, "height": H, "blocks": [...]}], "elapsed_ms": 620.5}
         or {"ok": false, "error": "..."}

Memory hygiene:
  - Runs in an isolated child process so the parent MCP server holds 0 MB of ONNX Runtime state.
  - Exits cleanly after `idle_timeout_s` seconds of inactivity (or stdin EOF), returning 100% of
    its ~900 MB RSS back to the OS. The parent transparently respawns it on the next OCR call.
"""
from __future__ import annotations

import argparse
from functools import cmp_to_key
import json
import logging
import os
import select
import sys
import time
from pathlib import Path
from typing import Any


def _silence_stdout_logging() -> None:
    """Keep stdout strictly reserved for JSON protocol responses."""
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, force=True)
    for name in ("RapidOCR", "rapidocr", "onnxruntime"):
        lg = logging.getLogger(name)
        lg.setLevel(logging.ERROR)
        lg.propagate = False


def _load_engine(threads: int) -> Any:
    import contextlib
    import io

    # Suppress any stray stdout prints from rapidocr / onnxruntime during model init
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        from rapidocr import ModelType, OCRVersion, RapidOCR

        eff_threads = max(1, min(int(threads), os.cpu_count() or 8))
        return RapidOCR(
            params={
                "Global.use_cls": False,
                "Det.ocr_version": OCRVersion.PPOCRV5,
                "Det.model_type": ModelType.MOBILE,
                "Rec.ocr_version": OCRVersion.PPOCRV5,
                "Rec.model_type": ModelType.MOBILE,
                "EngineConfig.onnxruntime.intra_op_num_threads": eff_threads,
            }
        )


def _ocr_tile(
    engine: Any,
    tile: Any,
    *,
    upscale_threshold_px: int,
    upscale_factor: float,
    buf: Any,
) -> tuple[list[dict[str, Any]], int, int]:
    import contextlib
    import cv2

    th, tw = tile.shape[:2]
    work = tile
    if upscale_threshold_px > 0 and tw < upscale_threshold_px and upscale_factor > 1.0:
        work = cv2.resize(
            tile,
            None,
            fx=upscale_factor,
            fy=upscale_factor,
            interpolation=cv2.INTER_CUBIC,
        )
    work_h, work_w = work.shape[:2]
    with contextlib.redirect_stdout(buf):
        res = engine(work)
    blocks: list[dict[str, Any]] = []
    if res is not None and getattr(res, "txts", None) is not None:
        for box, txt, sc in zip(res.boxes, res.txts, res.scores):
            xs = [max(0.0, min(1.0, float(pt[0]) / work_w)) for pt in box]
            ys = [max(0.0, min(1.0, float(pt[1]) / work_h)) for pt in box]
            blocks.append(
                {
                    "text": str(txt),
                    "x0": min(xs),
                    "y0": min(ys),
                    "x1": max(xs),
                    "y1": max(ys),
                    "conf": float(sc),
                }
            )
    return blocks, tw, th


def _merge_tiled_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate duplicate text detections created inside tile overlap seams."""
    merged: list[dict[str, Any]] = []
    for b in blocks:
        byc = 0.5 * (b["y0"] + b["y1"])
        bh = max(1e-5, b["y1"] - b["y0"])
        dup_idx: int | None = None
        for idx, prev in enumerate(merged):
            pyc = 0.5 * (prev["y0"] + prev["y1"])
            ph = max(1e-5, prev["y1"] - prev["y0"])
            if abs(byc - pyc) > max(bh, ph) * 0.65:
                continue
            ix0 = max(b["x0"], prev["x0"])
            ix1 = min(b["x1"], prev["x1"])
            ux0 = min(b["x0"], prev["x0"])
            ux1 = max(b["x1"], prev["x1"])
            hiou = max(0.0, ix1 - ix0) / max(1e-5, ux1 - ux0)
            if hiou >= 0.45:
                t1 = "".join(str(b["text"]).split())
                t2 = "".join(str(prev["text"]).split())
                if t1 == t2 or (t1 and t2 and (t1 in t2 or t2 in t1)):
                    dup_idx = idx
                    break
        if dup_idx is not None:
            if float(b.get("conf", 0.0)) > float(merged[dup_idx].get("conf", 0.0)):
                merged[dup_idx] = b
        else:
            merged.append(b)
    return merged


def _run_batch(
    engine: Any,
    paths: list[str],
    *,
    upscale_threshold_px: int,
    upscale_factor: float,
) -> tuple[list[dict[str, Any]], float]:
    import io
    import cv2

    t0 = time.perf_counter()
    pages: list[dict[str, Any]] = []
    buf = io.StringIO()
    for p in paths:
        img = cv2.imread(str(p))
        if img is None:
            pages.append({"path": str(p), "width": 0, "height": 0, "blocks": []})
            continue
        orig_h, orig_w = img.shape[:2]
        # Ultra-tall stitched screenshots (e.g. 486x4688) would be crushed to ~200px wide by
        # RapidOCR's default Global.max_side_len=2000; tile vertically with overlap instead!
        if orig_h > 1800 and (orig_h / max(1, orig_w)) > 2.5:
            tile_h = min(1280, max(960, orig_w * 2))
            overlap = min(160, max(80, tile_h // 8))
            step = max(200, tile_h - overlap)
            raw_blocks: list[dict[str, Any]] = []
            y_start = 0
            while y_start < orig_h:
                y_end = min(orig_h, y_start + tile_h)
                tile = img[y_start:y_end, :]
                t_blocks, _, th = _ocr_tile(
                    engine,
                    tile,
                    upscale_threshold_px=upscale_threshold_px,
                    upscale_factor=upscale_factor,
                    buf=buf,
                )
                for tb in t_blocks:
                    raw_blocks.append(
                        {
                            "text": tb["text"],
                            "x0": tb["x0"],
                            "y0": max(0.0, min(1.0, (y_start + tb["y0"] * th) / orig_h)),
                            "x1": tb["x1"],
                            "y1": max(0.0, min(1.0, (y_start + tb["y1"] * th) / orig_h)),
                            "conf": tb["conf"],
                        }
                    )
                if y_end >= orig_h:
                    break
                y_start += step
            blocks = _merge_tiled_blocks(raw_blocks)
        else:
            blocks, _, _ = _ocr_tile(
                engine,
                img,
                upscale_threshold_px=upscale_threshold_px,
                upscale_factor=upscale_factor,
                buf=buf,
            )

        # Same reading-order sort as mac_ocr_bbox.swift
        def _cmp(a: dict[str, Any], b: dict[str, Any]) -> int:
            if abs(a["y0"] - b["y0"]) > 0.010:
                return -1 if a["y0"] < b["y0"] else 1
            if a["x0"] != b["x0"]:
                return -1 if a["x0"] < b["x0"] else 1
            return 0

        blocks.sort(key=cmp_to_key(_cmp))
        pages.append(
            {
                "path": str(p),
                "width": int(orig_w),
                "height": int(orig_h),
                "blocks": blocks,
            }
        )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return pages, elapsed_ms


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Toco lazy RapidOCR PP-OCRv5_mobile worker")
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--idle-timeout", type=float, default=60.0)
    args = parser.parse_args(argv)

    _silence_stdout_logging()
    try:
        engine = _load_engine(args.threads)
    except Exception as exc:
        sys.stdout.write(json.dumps({"ready": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 1

    sys.stdout.write(json.dumps({"ready": True, "pid": os.getpid()}, ensure_ascii=False) + "\n")
    sys.stdout.flush()

    idle_timeout = max(1.0, float(args.idle_timeout))
    stdin_fd = sys.stdin.fileno()

    while True:
        # Wait for next line on stdin, or exit cleanly on idle timeout to reclaim RSS
        try:
            ready, _, _ = select.select([stdin_fd], [], [], idle_timeout)
        except (OSError, ValueError):
            break
        if not ready:
            break
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if req.get("cmd") == "shutdown":
                sys.stdout.write(json.dumps({"ok": True, "shutdown": True}) + "\n")
                sys.stdout.flush()
                break
            if req.get("cmd") == "ping":
                sys.stdout.write(json.dumps({"ok": True, "pid": os.getpid()}) + "\n")
                sys.stdout.flush()
                continue
            paths = [str(Path(p)) for p in (req.get("paths") or [])]
            thr = int(req.get("upscale_threshold_px", 720))
            fac = float(req.get("upscale_factor", 2.0))
            pages, elapsed_ms = _run_batch(
                engine,
                paths,
                upscale_threshold_px=thr,
                upscale_factor=fac,
            )
            resp = {"ok": True, "pages": pages, "elapsed_ms": elapsed_ms}
        except Exception as exc:
            resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
