"""Pluggable local OCR engine abstraction for Toco.

Provides swappable OCR backends behind a single unified `OcrPage` schema:
  [{"path": str, "width": int, "height": int,
    "blocks": [{"text": str, "x0": float, "y0": float, "x1": float, "y1": float, "conf": float}]}]

Built-in backends (selectable via `TOCO_OCR_BACKEND` or `set_default_ocr_backend()`):
  1. `vision` (DEFAULT — Scheme 1, ultra-lightweight):
     - Native macOS Apple Vision (`VNRecognizeTextRequestRevision3`, `.accurate`,
       `minimumTextHeight = 0.0`, `zh-Hans` + `en-US`).
     - Auto `2x Bicubic` upsampling when image width < `TOCO_OCR_UPSCALE_THRESHOLD` (default 720px,
       e.g. 486x1080 UVC capture frames) while keeping output bboxes normalized to original size.
     - Footprint: 0 MB idle RSS, ~106 MB peak, ~220 ms/frame.
  2. `hybrid` (Scheme 2 — fast/accurate dual-channel):
     - `purpose="locate"` (e.g. `tap(exact_text=...)`) -> `vision` (~220 ms, 0 MB idle).
     - `purpose="extract"` (e.g. `extract_items`, `ocr_text`, `distill`) -> `rapidocr`
       (`PP-OCRv5_mobile` + `2x Bicubic` in a lazy worker subprocess that auto-exits after
       `TOCO_OCR_IDLE_TIMEOUT_S` seconds of inactivity, default 60s -> 0 MB idle RSS).
     - Automatically falls back to `vision` if `rapidocr` / `onnxruntime` is not installed.
  3. `rapidocr`:
     - Routes all OCR calls through the lazy `PP-OCRv5_mobile` subprocess (auto-reclaim on idle).

Custom backends can be plugged in anytime via `register_ocr_backend(name, backend_or_factory)`.
"""
from __future__ import annotations

import atexit
import importlib.util
import json
import logging
import os
import re
import select
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Literal, Protocol, runtime_checkable

from PIL import Image

logger = logging.getLogger(__name__)

OcrPurpose = Literal["locate", "extract"]
OcrRunner = Callable[[list[str]], tuple[list[dict[str, Any]], float]]

# ---------------------------------------------------------------------------
# Apple Vision Swift CLI source (Revision 3 + minimumTextHeight = 0.0)
# ---------------------------------------------------------------------------

_MAC_OCR_BBOX_SWIFT = r"""
import Foundation
import Vision
import AppKit

struct Block: Codable {
    let text: String
    let x0: Double
    let y0: Double
    let x1: Double
    let y1: Double
    let conf: Float
}
struct FileOut: Codable {
    let path: String
    let width: Int
    let height: Int
    let blocks: [Block]
}

let args = Array(CommandLine.arguments.dropFirst())
var outputs = Array<FileOut?>(repeating: nil, count: args.count)
let lock = NSLock()

DispatchQueue.concurrentPerform(iterations: args.count) { idx in
    let path = args[idx]
    var blocks: [Block] = []
    var width = 0
    var height = 0
    if let nsImg = NSImage(contentsOfFile: path),
       let cgImg = nsImg.cgImage(forProposedRect: nil, context: nil, hints: nil) {
        width = cgImg.width
        height = cgImg.height
        let req = VNRecognizeTextRequest()
        req.revision = VNRecognizeTextRequestRevision3
        req.recognitionLevel = .accurate
        req.usesLanguageCorrection = true
        req.recognitionLanguages = ["zh-Hans", "en-US"]
        req.minimumTextHeight = 0.0
        let handler = VNImageRequestHandler(cgImage: cgImg, options: [:])
        try? handler.perform([req])
        for o in (req.results ?? []) {
            if let cand = o.topCandidates(1).first {
                let x0 = Double(o.boundingBox.origin.x)
                let x1 = x0 + Double(o.boundingBox.width)
                let y1 = 1.0 - Double(o.boundingBox.origin.y)
                let y0 = y1 - Double(o.boundingBox.height)
                blocks.append(Block(text: cand.string, x0: x0, y0: y0, x1: x1, y1: y1, conf: cand.confidence))
            }
        }
        blocks.sort { abs($0.y0 - $1.y0) > 0.010 ? $0.y0 < $1.y0 : $0.x0 < $1.x0 }
    }
    lock.lock()
    outputs[idx] = FileOut(path: path, width: width, height: height, blocks: blocks)
    lock.unlock()
}

let enc = JSONEncoder()
enc.outputFormatting = [.withoutEscapingSlashes]
let finalOut = outputs.compactMap { $0 }
if let data = try? enc.encode(finalOut), let str = String(data: data, encoding: .utf8) {
    print(str)
}
""".strip()

_COMPILE_LOCK = threading.Lock()
_DEFAULT_UPSCALE_THRESHOLD_PX: int | None = None
_DEFAULT_IDLE_TIMEOUT_S: float | None = None


def configure_ocr_defaults(
    *,
    idle_timeout_s: float | None = None,
    upscale_threshold_px: int | None = None,
) -> None:
    """Propagate TocoSettings OCR defaults into built-in backends."""
    global _DEFAULT_IDLE_TIMEOUT_S, _DEFAULT_UPSCALE_THRESHOLD_PX
    if idle_timeout_s is not None:
        _DEFAULT_IDLE_TIMEOUT_S = max(1.0, float(idle_timeout_s))
    if upscale_threshold_px is not None:
        _DEFAULT_UPSCALE_THRESHOLD_PX = max(0, int(upscale_threshold_px))


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            return max(minimum, int(raw))
        except ValueError:
            pass
    return default


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            return max(minimum, float(raw))
        except ValueError:
            pass
    return default


def is_rapidocr_installed() -> bool:
    """Return True if `rapidocr` and `onnxruntime` are importable in the current Python env."""
    return (
        importlib.util.find_spec("rapidocr") is not None
        and importlib.util.find_spec("onnxruntime") is not None
    )


def ensure_mac_ocr_binary(bin_dir: str | Path | None = None) -> Path:
    """Compile (when missing or Swift source updated) and return the Apple Vision OCR binary."""
    env_bin = os.environ.get("TOCO_MAC_OCR_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin)

    base = Path(bin_dir) if bin_dir else (Path(__file__).resolve().parents[3] / "data" / "bin")
    base.mkdir(parents=True, exist_ok=True)
    bin_path = base / "mac_ocr_bbox"
    src_path = base / "mac_ocr_bbox.swift"

    with _COMPILE_LOCK:
        need_compile = not (bin_path.is_file() and os.access(bin_path, os.X_OK))
        if not need_compile:
            try:
                if not src_path.is_file() or src_path.read_text(encoding="utf-8").strip() != _MAC_OCR_BBOX_SWIFT:
                    need_compile = True
            except OSError:
                need_compile = True

        if not need_compile:
            return bin_path

        src_path.write_text(_MAC_OCR_BBOX_SWIFT + "\n", encoding="utf-8")
        tmp_bin = base / f".mac_ocr_bbox.{os.getpid()}.tmp"
        try:
            subprocess.run(
                ["swiftc", "-O", str(src_path), "-o", str(tmp_bin)],
                check=True,
                capture_output=True,
                text=True,
                timeout=60.0,
            )
            os.replace(tmp_bin, bin_path)
        finally:
            if tmp_bin.exists():
                try:
                    tmp_bin.unlink()
                except OSError:
                    pass
    return bin_path


def _upscale_bicubic_file(src_path: Path, dst_path: Path, factor: float) -> tuple[int, int]:
    """Read `src_path`, upscale by `factor` via Bicubic (`cv2.INTER_CUBIC` preferred), save to `dst_path`.

    Returns `(orig_w, orig_h)`.
    """
    try:
        import cv2

        img = cv2.imread(str(src_path))
        if img is not None:
            orig_h, orig_w = img.shape[:2]
            up = cv2.resize(img, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC)
            cv2.imwrite(str(dst_path), up)
            return int(orig_w), int(orig_h)
    except Exception:
        pass

    with Image.open(src_path) as im:
        orig_w, orig_h = im.size
        up = im.convert("RGB").resize(
            (int(round(orig_w * factor)), int(round(orig_h * factor))),
            Image.Resampling.BICUBIC,
        )
        up.save(dst_path)
        return int(orig_w), int(orig_h)


# ---------------------------------------------------------------------------
# Backend Protocol & Concrete Implementations
# ---------------------------------------------------------------------------


@runtime_checkable
class OcrBackend(Protocol):
    name: str

    def run(
        self,
        image_paths: list[str | Path],
        *,
        purpose: OcrPurpose = "extract",
        bin_dir: str | Path | None = None,
    ) -> tuple[list[dict[str, Any]], float]: ...

    def status(self) -> dict[str, Any]: ...

    def shutdown(self) -> None: ...


class VisionOcrBackend:
    """Scheme 1 (DEFAULT): Apple Vision (Rev3, minH=0.0) + auto 2x Bicubic for low-width frames."""

    name = "vision"

    def __init__(
        self,
        *,
        upscale_threshold_px: int | None = None,
        upscale_factor: float = 2.0,
    ) -> None:
        self._upscale_threshold_px = upscale_threshold_px
        self._upscale_factor = float(upscale_factor)

    def _effective_threshold(self) -> int:
        if self._upscale_threshold_px is not None:
            return max(0, int(self._upscale_threshold_px))
        if _DEFAULT_UPSCALE_THRESHOLD_PX is not None:
            return _DEFAULT_UPSCALE_THRESHOLD_PX
        return _env_int("TOCO_OCR_UPSCALE_THRESHOLD", 720, minimum=0)

    def run(
        self,
        image_paths: list[str | Path],
        *,
        purpose: OcrPurpose = "extract",
        bin_dir: str | Path | None = None,
    ) -> tuple[list[dict[str, Any]], float]:
        del purpose  # Vision handles both locate and extract identically
        if not image_paths:
            return [], 0.0

        bin_path = ensure_mac_ocr_binary(bin_dir)
        threshold = self._effective_threshold()
        factor = self._upscale_factor

        t0 = time.perf_counter()
        orig_meta: list[tuple[str, int | None, int | None]] = []
        run_paths: list[str] = []

        with tempfile.TemporaryDirectory(prefix="toco_vis_up_") as td:
            td_path = Path(td)
            for idx, raw_p in enumerate(image_paths):
                p = Path(raw_p)
                orig_str = str(p)
                orig_w: int | None = None
                orig_h: int | None = None
                target_path = orig_str

                if threshold > 0 and factor > 1.0 and p.is_file():
                    try:
                        with Image.open(p) as im:
                            orig_w, orig_h = im.size
                        if orig_w < threshold:
                            up_p = td_path / f"up_{idx}.png"
                            orig_w, orig_h = _upscale_bicubic_file(p, up_p, factor)
                            target_path = str(up_p)
                    except Exception:
                        pass

                orig_meta.append((orig_str, orig_w, orig_h))
                run_paths.append(target_path)

            vis_timeout = max(10.0, _env_float("TOCO_VISION_OCR_TIMEOUT_S", 10.0, minimum=5.0) * len(run_paths))
            try:
                res = subprocess.run(
                    [str(bin_path), *run_paths],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=vis_timeout,
                )
            except subprocess.TimeoutExpired:
                logger.warning("Apple Vision OCR timed out after %.1fs on %d frame(s)", vis_timeout, len(run_paths))
                return [
                    {"path": orig_str, "width": orig_w or 0, "height": orig_h or 0, "blocks": []}
                    for orig_str, orig_w, orig_h in orig_meta
                ], round((time.perf_counter() - t0) * 1000.0, 1)
            raw_out = (res.stdout or "").strip()
            if not raw_out:
                logger.warning("Apple Vision OCR returned empty stdout (stderr=%s)", (res.stderr or "")[:200])
                pages = [
                    {"path": orig_str, "width": orig_w or 0, "height": orig_h or 0, "blocks": []}
                    for orig_str, orig_w, orig_h in orig_meta
                ]
            else:
                try:
                    pages = json.loads(raw_out)
                except json.JSONDecodeError as exc:
                    logger.warning("Apple Vision OCR returned invalid JSON: %s", exc)
                    pages = [
                        {"path": orig_str, "width": orig_w or 0, "height": orig_h or 0, "blocks": []}
                        for orig_str, orig_w, orig_h in orig_meta
                    ]

        # Restore original path + original pixel dimensions (bboxes are already normalized 0..1)
        for idx, page in enumerate(pages):
            if idx < len(orig_meta):
                orig_str, orig_w, orig_h = orig_meta[idx]
                page["path"] = orig_str
                if orig_w is not None and orig_h is not None:
                    page["width"] = orig_w
                    page["height"] = orig_h

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return pages, elapsed_ms

    def status(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "engine": "apple_vision_rev3",
            "upscale_threshold_px": self._effective_threshold(),
            "upscale_factor": self._upscale_factor,
            "idle_rss_mb": 0,
        }

    def shutdown(self) -> None:
        return None


class RapidOcrSubprocessBackend:
    """Lazy RapidOCR (PP-OCRv5_mobile) worker subprocess with idle timeout auto-reclaim."""

    name = "rapidocr"

    def __init__(
        self,
        *,
        idle_timeout_s: float | None = None,
        threads: int | None = None,
        upscale_threshold_px: int | None = None,
        upscale_factor: float = 2.0,
        fallback_backend: OcrBackend | None = None,
    ) -> None:
        self._idle_timeout_s = idle_timeout_s
        self._threads = threads
        self._upscale_threshold_px = upscale_threshold_px
        self._upscale_factor = float(upscale_factor)
        self._fallback = fallback_backend or VisionOcrBackend(
            upscale_threshold_px=upscale_threshold_px,
            upscale_factor=upscale_factor,
        )
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._stdout_buf = bytearray()
        self._stderr_file: Any | None = None
        self._last_error: str | None = None
        self._io_timeout_s: float = _env_float("TOCO_RAPIDOCR_IO_TIMEOUT_S", 30.0, minimum=3.0)

    def _effective_idle_timeout(self) -> float:
        if self._idle_timeout_s is not None:
            return max(1.0, float(self._idle_timeout_s))
        if _DEFAULT_IDLE_TIMEOUT_S is not None:
            return _DEFAULT_IDLE_TIMEOUT_S
        return _env_float("TOCO_OCR_IDLE_TIMEOUT_S", 60.0, minimum=1.0)

    def _effective_threads(self) -> int:
        if self._threads is not None:
            return max(1, int(self._threads))
        return _env_int("TOCO_RAPIDOCR_THREADS", 8, minimum=1)

    def _effective_threshold(self) -> int:
        if self._upscale_threshold_px is not None:
            return max(0, int(self._upscale_threshold_px))
        if _DEFAULT_UPSCALE_THRESHOLD_PX is not None:
            return _DEFAULT_UPSCALE_THRESHOLD_PX
        return _env_int("TOCO_OCR_UPSCALE_THRESHOLD", 720, minimum=0)

    def is_worker_alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def _read_stderr_tail_locked(self) -> str:
        f = self._stderr_file
        if f is None:
            return ""
        try:
            f.flush()
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 4096))
            raw = f.read()
            txt = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            return txt[-400:].strip()
        except Exception:
            return ""

    def _readline_with_timeout(self, proc: subprocess.Popen[bytes], timeout_s: float) -> str:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        deadline = time.monotonic() + float(timeout_s)
        while True:
            nl = self._stdout_buf.find(b"\n")
            if nl >= 0:
                line = bytes(self._stdout_buf[: nl + 1])
                del self._stdout_buf[: nl + 1]
                return line.decode("utf-8", errors="replace")
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                raise TimeoutError(f"rapidocr worker timed out waiting for stdout ({timeout_s:.1f}s)")
            ready, _, _ = select.select([fd], [], [], rem)
            if not ready:
                raise TimeoutError(f"rapidocr worker timed out waiting for stdout ({timeout_s:.1f}s)")
            chunk = os.read(fd, 4096)
            if not chunk:
                if self._stdout_buf:
                    line = bytes(self._stdout_buf)
                    self._stdout_buf.clear()
                    return line.decode("utf-8", errors="replace")
                return ""
            self._stdout_buf.extend(chunk)

    def _terminate_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._stdout_buf.clear()
        stderr_f = self._stderr_file
        self._stderr_file = None
        if proc is not None:
            try:
                if proc.poll() is None and proc.stdin is not None:
                    try:
                        proc.stdin.write((json.dumps({"cmd": "shutdown"}) + "\n").encode("utf-8"))
                        proc.stdin.flush()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            try:
                                proc.wait(timeout=1.0)
                            except subprocess.TimeoutExpired:
                                pass
            except Exception:
                pass
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
        if stderr_f is not None:
            try:
                stderr_f.close()
            except OSError:
                pass

    def _ensure_worker_locked(self) -> subprocess.Popen[bytes]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._terminate_locked()

        env = os.environ.copy()
        src_root = str(Path(__file__).resolve().parents[2])
        cur_pp = env.get("PYTHONPATH", "")
        if src_root not in cur_pp.split(os.pathsep):
            env["PYTHONPATH"] = f"{src_root}{os.pathsep}{cur_pp}" if cur_pp else src_root

        cmd = [
            sys.executable,
            "-m",
            "toco.tools._rapidocr_worker",
            "--threads",
            str(self._effective_threads()),
            "--idle-timeout",
            str(self._effective_idle_timeout()),
        ]
        self._stderr_file = tempfile.TemporaryFile(mode="w+b")
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._stderr_file,
                bufsize=0,
                env=env,
            )
        except Exception:
            self._terminate_locked()
            raise
        self._proc = proc
        self._stdout_buf.clear()
        try:
            ready_line = self._readline_with_timeout(proc, self._io_timeout_s)
            if not ready_line:
                rc = proc.poll()
                stderr_tail = self._read_stderr_tail_locked()
                self._terminate_locked()
                raise RuntimeError(f"rapidocr worker exited before ready (rc={rc}; stderr={stderr_tail})")
            ready_msg = json.loads(ready_line)
            if not ready_msg.get("ready"):
                stderr_tail = self._read_stderr_tail_locked()
                self._terminate_locked()
                raise RuntimeError(str(ready_msg.get("error") or f"rapidocr worker init failed ({stderr_tail})"))
        except Exception as exc:
            stderr_tail = self._read_stderr_tail_locked()
            self._terminate_locked()
            if isinstance(exc, RuntimeError):
                raise
            raise RuntimeError(f"rapidocr worker ready failed: {exc}; stderr={stderr_tail}") from exc

        self._last_error = None
        return proc

    def _call_worker_once(
        self,
        paths: list[str],
        *,
        threshold: int,
        factor: float,
    ) -> tuple[list[dict[str, Any]], float]:
        proc = self._ensure_worker_locked()
        assert proc.stdin is not None and proc.stdout is not None
        req = {
            "paths": paths,
            "upscale_threshold_px": threshold,
            "upscale_factor": factor,
        }
        proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()
        resp_line = self._readline_with_timeout(proc, self._io_timeout_s)
        if not resp_line:
            stderr_tail = self._read_stderr_tail_locked()
            raise EOFError(f"rapidocr worker closed stdout (stderr={stderr_tail})")
        resp = json.loads(resp_line)
        if not resp.get("ok"):
            raise RuntimeError(str(resp.get("error") or "rapidocr worker returned ok=false"))
        return list(resp.get("pages") or []), float(resp.get("elapsed_ms") or 0.0)

    def run(
        self,
        image_paths: list[str | Path],
        *,
        purpose: OcrPurpose = "extract",
        bin_dir: str | Path | None = None,
    ) -> tuple[list[dict[str, Any]], float]:
        if not image_paths:
            return [], 0.0
        if not is_rapidocr_installed():
            self._last_error = "rapidocr/onnxruntime not installed; falling back to vision"
            logger.warning(self._last_error)
            return self._fallback.run(image_paths, purpose=purpose, bin_dir=bin_dir)

        str_paths = [str(Path(p)) for p in image_paths]
        threshold = self._effective_threshold()
        factor = self._upscale_factor

        with self._lock:
            # Retry once in case the worker exited right on the idle-timeout boundary
            last_exc: Exception | None = None
            for attempt in range(2):
                try:
                    return self._call_worker_once(str_paths, threshold=threshold, factor=factor)
                except (EOFError, BrokenPipeError, OSError) as exc:
                    last_exc = exc
                    self._terminate_locked()
                    if attempt == 0:
                        continue
                except Exception as exc:
                    last_exc = exc
                    self._terminate_locked()
                    break

            self._last_error = f"{type(last_exc).__name__}: {last_exc}"
            logger.warning("RapidOCR worker failed (%s); falling back to Apple Vision.", self._last_error)

        return self._fallback.run(image_paths, purpose=purpose, bin_dir=bin_dir)

    def status(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "engine": "rapidocr_ppocrv5_mobile_subprocess",
            "installed": is_rapidocr_installed(),
            "worker_alive": self.is_worker_alive(),
            "worker_pid": self._proc.pid if self.is_worker_alive() and self._proc is not None else None,
            "idle_timeout_s": self._effective_idle_timeout(),
            "threads": self._effective_threads(),
            "upscale_threshold_px": self._effective_threshold(),
            "upscale_factor": self._upscale_factor,
            "last_error": self._last_error,
        }

    def shutdown(self) -> None:
        with self._lock:
            self._terminate_locked()


class HybridOcrBackend:
    """Scheme 2: Dual-channel OCR — fast Vision for `locate`, accurate lazy RapidOCR for `extract`."""

    name = "hybrid"

    def __init__(
        self,
        *,
        locate_backend: OcrBackend | None = None,
        extract_backend: OcrBackend | None = None,
    ) -> None:
        self.locate_backend: OcrBackend = locate_backend or VisionOcrBackend()
        self.extract_backend: OcrBackend = extract_backend or RapidOcrSubprocessBackend(
            fallback_backend=self.locate_backend
        )

    def run(
        self,
        image_paths: list[str | Path],
        *,
        purpose: OcrPurpose = "extract",
        bin_dir: str | Path | None = None,
    ) -> tuple[list[dict[str, Any]], float]:
        target = self.locate_backend if purpose == "locate" else self.extract_backend
        return target.run(image_paths, purpose=purpose, bin_dir=bin_dir)

    def status(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "locate": self.locate_backend.status(),
            "extract": self.extract_backend.status(),
        }

    def shutdown(self) -> None:
        self.locate_backend.shutdown()
        self.extract_backend.shutdown()


# ---------------------------------------------------------------------------
# Pluggable Registry & Module-Level Entry Points
# ---------------------------------------------------------------------------

_REGISTRY_LOCK = threading.Lock()
_BACKEND_FACTORIES: dict[str, Callable[[], OcrBackend]] = {}
_BACKEND_INSTANCES: dict[str, OcrBackend] = {}
_DEFAULT_BACKEND_OVERRIDE: str | None = None


def register_ocr_backend(name: str, backend_or_factory: OcrBackend | Callable[[], OcrBackend]) -> None:
    """Register (or replace) a named OCR backend in the global registry."""
    key = name.strip().lower()
    if not key:
        raise ValueError("OCR backend name must be non-empty")
    with _REGISTRY_LOCK:
        old = _BACKEND_INSTANCES.pop(key, None)
        if old is not None:
            try:
                old.shutdown()
            except Exception:
                pass
        if isinstance(backend_or_factory, OcrBackend):
            _BACKEND_INSTANCES[key] = backend_or_factory
            _BACKEND_FACTORIES[key] = lambda b=backend_or_factory: b
        else:
            _BACKEND_FACTORIES[key] = backend_or_factory


def _register_builtin_backends() -> None:
    def _make_vision() -> OcrBackend:
        return VisionOcrBackend()

    def _make_rapidocr() -> OcrBackend:
        return RapidOcrSubprocessBackend(fallback_backend=get_ocr_backend("vision"))

    def _make_hybrid() -> OcrBackend:
        return HybridOcrBackend(
            locate_backend=get_ocr_backend("vision"),
            extract_backend=get_ocr_backend("rapidocr"),
        )

    _BACKEND_FACTORIES.setdefault("vision", _make_vision)
    _BACKEND_FACTORIES.setdefault("rapidocr", _make_rapidocr)
    _BACKEND_FACTORIES.setdefault("hybrid", _make_hybrid)


_register_builtin_backends()


def list_ocr_backends() -> list[str]:
    with _REGISTRY_LOCK:
        return sorted(_BACKEND_FACTORIES.keys())


def get_default_ocr_backend_name() -> str:
    """Resolve active OCR backend name: programmatic override > `TOCO_OCR_BACKEND` > `'vision'`."""
    if _DEFAULT_BACKEND_OVERRIDE:
        return _DEFAULT_BACKEND_OVERRIDE
    env_val = os.environ.get("TOCO_OCR_BACKEND", "").strip().lower()
    if env_val and env_val in _BACKEND_FACTORIES:
        return env_val
    if env_val:
        logger.warning("Unknown TOCO_OCR_BACKEND=%r; falling back to 'vision'.", env_val)
    return "vision"


def set_default_ocr_backend(name: str | None) -> str:
    """Programmatically set (or reset with None) the default OCR backend."""
    global _DEFAULT_BACKEND_OVERRIDE
    if name is None:
        _DEFAULT_BACKEND_OVERRIDE = None
        return get_default_ocr_backend_name()
    key = name.strip().lower()
    if key not in _BACKEND_FACTORIES:
        raise ValueError(f"Unknown OCR backend {name!r}; available: {list_ocr_backends()}")
    _DEFAULT_BACKEND_OVERRIDE = key
    return key


def get_ocr_backend(name: str | None = None) -> OcrBackend:
    key = (name or get_default_ocr_backend_name()).strip().lower()
    with _REGISTRY_LOCK:
        inst = _BACKEND_INSTANCES.get(key)
        if inst is not None:
            return inst
        factory = _BACKEND_FACTORIES.get(key)
        if factory is None:
            raise ValueError(f"Unknown OCR backend {key!r}; available: {sorted(_BACKEND_FACTORIES.keys())}")
    # Build outside lock so hybrid/rapidocr can resolve sub-backends without deadlocking
    created = factory()
    with _REGISTRY_LOCK:
        existing = _BACKEND_INSTANCES.get(key)
        if existing is not None:
            return existing
        _BACKEND_INSTANCES[key] = created
        return created


def run_ocr(
    image_paths: list[str | Path],
    *,
    purpose: OcrPurpose = "extract",
    backend: str | None = None,
    bin_dir: str | Path | None = None,
) -> tuple[list[dict[str, Any]], float]:
    """Run the configured pluggable OCR backend on `image_paths`."""
    eng = get_ocr_backend(backend)
    return eng.run(image_paths, purpose=purpose, bin_dir=bin_dir)


def get_ocr_status(backend: str | None = None) -> dict[str, Any]:
    """Return non-destructive runtime diagnostics for `doctor()` (never spawns idle worker)."""
    active_name = (backend or get_default_ocr_backend_name()).strip().lower()
    eng = get_ocr_backend(active_name)
    return {
        "active_backend": active_name,
        "available_backends": list_ocr_backends(),
        "rapidocr_installed": is_rapidocr_installed(),
        "details": eng.status(),
    }


def shutdown_all_ocr_backends() -> None:
    """Cleanly terminate any live background OCR workers (registered with atexit)."""
    with _REGISTRY_LOCK:
        instances = list(_BACKEND_INSTANCES.values())
    for inst in instances:
        try:
            inst.shutdown()
        except Exception:
            pass


atexit.register(shutdown_all_ocr_backends)


# ---------------------------------------------------------------------------
# Unified Local OCR Exact-Text Matcher (shared by `locate.py` and `script_sandbox.py`)
# ---------------------------------------------------------------------------

_OCR_ICON_PREFIX_RE = re.compile(r"^[\W_0-9A-Za-z©®™•·★☆⚡🔍⚙山皿國し凉]{1,2}\s*")
_OCR_EDGE_PUNCT_RE = re.compile(r"^[^\u4e00-\u9fffA-Za-z0-9]{0,2}|[^\u4e00-\u9fffA-Za-z0-9]{0,2}$")
_ASCII_WORD_RE = re.compile(r"[A-Za-z]{2,}")


def _extract_block_center_norm(
    b: dict[str, Any],
    *,
    image_size: tuple[int, int] | None = None,
) -> tuple[float, float]:
    bx = b.get("bbox_norm")
    if isinstance(bx, (list, tuple)) and len(bx) == 4:
        x0, y0, x1, y1 = (float(bx[0]), float(bx[1]), float(bx[2]), float(bx[3]))
        if max(x1, y1) > 1.5:
            x0, y0, x1, y1 = x0 / 1000.0, y0 / 1000.0, x1 / 1000.0, y1 / 1000.0
    else:
        x0 = float(b.get("x0", 0.0))
        y0 = float(b.get("y0", 0.0))
        x1 = float(b.get("x1", 0.0))
        y1 = float(b.get("y1", 0.0))
        if max(x1, y1) > 1.5 and image_size is not None:
            w, h = max(1.0, float(image_size[0])), max(1.0, float(image_size[1]))
            x0, y0, x1, y1 = x0 / w, y0 / h, x1 / w, y1 / h
    return (x0 + x1) * 0.5, (y0 + y1) * 0.5


def match_ocr_exact_blocks(
    blocks: list[dict[str, Any]],
    target_text: str,
    *,
    image_size: tuple[int, int] | None = None,
) -> tuple[str, list[float] | None, dict[str, Any] | None, str]:
    """Unified 3-tier exact-text matcher over OCR blocks:
      - Tier 1 (`exact`): strict literal equality (after `.strip()`).
      - Tier 2a (`stripped_icon_prefix`): whitespace-compact equality OR stripping known leading/trailing
        icon-artifact characters (unique match across screen only).
      - Tier 2b (`low_conf_single_prefix`): for low-confidence blocks (`conf <= 0.50`) where dark-mode
        Material outline icons get misread as a random single Hanzi (e.g. `头工具`, `白办公`, `山 热门排行榜`),
        strip 1 leading character + optional space and require exact unique match.

    Returns `(status, point_norm_or_None, matched_block_or_None, match_mode)` where
    `status in {"unique", "ambiguous", "not_found"}`.
    """
    target = str(target_text or "").strip()
    target_compact = re.sub(r"\s+", "", target)
    if not target_compact:
        return "not_found", None, None, "empty"

    in_band: list[tuple[dict[str, Any], float, float]] = []
    for b in blocks:
        cx, cy = _extract_block_center_norm(b, image_size=image_size)
        # Skip Android status bar (<=4.5%) and system 3-button nav bar (>=95.5%), preserving App bottom tabs
        if not (0.045 < cy < 0.955 and 0.01 < cx < 0.99):
            continue
        in_band.append((b, cx, cy))

    def _to_norm(cx: float, cy: float) -> list[float]:
        return [round(max(0.0, min(1000.0, cx * 1000.0)), 1), round(max(0.0, min(1000.0, cy * 1000.0)), 1)]

    # Tier 1: strict literal equality
    strict_hits = [item for item in in_band if str(item[0].get("text") or "").strip() == target]
    if len(strict_hits) == 1:
        b, cx, cy = strict_hits[0]
        return "unique", _to_norm(cx, cy), b, "exact"
    if len(strict_hits) > 1:
        return "ambiguous", None, {"match_count": len(strict_hits)}, "exact"

    # Tier 2a: whitespace-compact or known icon-prefix/edge-punct stripping
    relaxed_hits: list[tuple[dict[str, Any], float, float]] = []
    for b, cx, cy in in_band:
        raw = str(b.get("text") or "").strip()
        if not raw:
            continue
        compact = re.sub(r"\s+", "", raw)
        if compact == target_compact:
            relaxed_hits.append((b, cx, cy))
            continue
        s1 = _OCR_ICON_PREFIX_RE.sub("", raw, count=1).strip()
        if s1 and (s1 == target or re.sub(r"\s+", "", s1) == target_compact):
            relaxed_hits.append((b, cx, cy))
            continue
        s2 = _OCR_EDGE_PUNCT_RE.sub("", compact)
        if s2 and s2 == target_compact:
            relaxed_hits.append((b, cx, cy))
    if len(relaxed_hits) == 1:
        b, cx, cy = relaxed_hits[0]
        return "unique", _to_norm(cx, cy), b, "stripped_icon_prefix"
    if len(relaxed_hits) > 1:
        return "ambiguous", None, {"match_count": len(relaxed_hits)}, "stripped_icon_prefix"

    # Tier 2b: low-confidence (<=0.50) single leading pseudo-icon char (e.g. dark-mode outline icons)
    low_conf_hits: list[tuple[dict[str, Any], float, float]] = []
    for b, cx, cy in in_band:
        raw = str(b.get("text") or "").strip()
        conf = float(b.get("conf", b.get("confidence", 1.0)))
        if len(raw) >= len(target_compact) + 1 and conf <= 0.50:
            tail = re.sub(r"\s+", "", raw[1:].lstrip())
            if tail == target_compact:
                low_conf_hits.append((b, cx, cy))
    if len(low_conf_hits) == 1:
        b, cx, cy = low_conf_hits[0]
        return "unique", _to_norm(cx, cy), b, "low_conf_single_prefix"
    if len(low_conf_hits) > 1:
        return "ambiguous", None, {"match_count": len(low_conf_hits)}, "low_conf_single_prefix"

    return "not_found", None, None, "none"


def locate_ocr_exact_on_image(
    img: Image.Image,
    exact_text: str,
    *,
    ocr_backend: str | None = None,
    ocr_runner: OcrRunner | None = None,
) -> tuple[str, list[float] | None, dict[str, Any] | None, str]:
    """Run local OCR on `img` and match `exact_text` via `match_ocr_exact_blocks`.

    In `hybrid` mode, if Vision (`purpose='locate'`) misses an ASCII-word target (e.g. dark-mode
    `YouTube` misread as `Youlube`) and RapidOCR is installed, retries once with `rapidocr`.
    """
    target = str(exact_text or "").strip()
    if not target:
        return "not_found", None, None, "empty"

    with tempfile.TemporaryDirectory(prefix="toco_ocr_loc_") as td:
        tmp_png = Path(td) / "frame.png"
        img.convert("RGB").save(tmp_png, format="PNG")
        if ocr_runner is not None:
            raw_out = ocr_runner([str(tmp_png)])
        else:
            raw_out = run_ocr([str(tmp_png)], purpose="locate", backend=ocr_backend)

        def _extract_blocks(out: Any) -> list[dict[str, Any]]:
            if isinstance(out, tuple):
                pages = out[0] or []
                return list(pages[0].get("blocks") or []) if pages and isinstance(pages[0], dict) else []
            if isinstance(out, list) and out and isinstance(out[0], dict) and "blocks" in out[0]:
                return list(out[0].get("blocks") or [])
            return list(out or [])

        blocks = _extract_blocks(raw_out)
        status, pt_norm, blk, mode = match_ocr_exact_blocks(blocks, target, image_size=img.size)
        if (
            status == "not_found"
            and ocr_runner is None
            and _ASCII_WORD_RE.search(target)
            and (ocr_backend or get_default_ocr_backend_name()).strip().lower() == "hybrid"
            and is_rapidocr_installed()
        ):
            try:
                fb_out = run_ocr([str(tmp_png)], purpose="extract", backend="rapidocr")
                fb_blocks = _extract_blocks(fb_out)
                fb_status, fb_pt, fb_blk, fb_mode = match_ocr_exact_blocks(fb_blocks, target, image_size=img.size)
                if fb_status != "not_found":
                    return fb_status, fb_pt, fb_blk, f"rapidocr_fallback:{fb_mode}"
            except Exception:
                pass
        return status, pt_norm, blk, mode
