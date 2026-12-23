"""Isolated read-only Python computation & image-analysis sandbox for Toco agents.

Design goals:
- Zero host side effects & HAL-clean: runs in a fresh `multiprocessing(spawn)` isolated process
  (zero `subprocess` import, preserving Toco's strict HAL isolation guard) with stripped secrets
  in child `os.environ`, blocked filesystem/network/subprocess/ADB access, AST pre-flight check,
  curated safe builtins/imports, CPU rlimit, and hard wall-clock kill timeout.
- Smartphone-native ergonomics: automatically pre-injects the lossless PNG screenshot (`img`) plus
  `[0..1000]` normalized helpers (`norm_to_px`, `px_to_norm`, `crop_norm`, `sample_rgb`, `sample_hex`,
  `rgb_distance`), stdlib math/date/regex modules, PIL, and numpy (if installed).
- Optional visual return: assigning a `PIL.Image` to `out_img` returns it cleanly for MediaStore saving.
"""
from __future__ import annotations

import ast
import builtins as _builtins
import calendar
import collections
import colorsys
from dataclasses import dataclass
import datetime
from decimal import Decimal
import io
import itertools
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import statistics
import sys
import tempfile
import time
import traceback
import types
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps, ImageStat

MAX_CODE_CHARS = 12_000
MAX_STDOUT_CHARS = 12_000
DEFAULT_TIMEOUT_S = 5.0
MAX_TIMEOUT_S = 10.0

ALLOWED_IMPORTS: frozenset[str] = frozenset(
    {
        "math",
        "cmath",
        "decimal",
        "fractions",
        "statistics",
        "random",
        "itertools",
        "functools",
        "operator",
        "collections",
        "heapq",
        "bisect",
        "string",
        "re",
        "json",
        "datetime",
        "calendar",
        "colorsys",
        "unicodedata",
        "difflib",
        "textwrap",
        "base64",
        "hashlib",
        "PIL",
        "PIL.Image",
        "PIL.ImageDraw",
        "PIL.ImageStat",
        "PIL.ImageChops",
        "PIL.ImageFilter",
        "PIL.ImageOps",
        "numpy",
    }
)

FORBIDDEN_CALLS: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "open",
        "__import__",
        "input",
        "breakpoint",
        "globals",
        "locals",
        "vars",
        "dir",
        "getattr",
        "setattr",
        "delattr",
        "memoryview",
    }
)

FORBIDDEN_ATTRS: frozenset[str] = frozenset(
    {
        "__class__",
        "__base__",
        "__bases__",
        "__mro__",
        "__subclasses__",
        "__globals__",
        "__builtins__",
        "__import__",
        "__loader__",
        "__spec__",
        "__code__",
        "__closure__",
        "__dict__",
        "__getattribute__",
        "__setattr__",
        "__delattr__",
        "__reduce__",
        "__reduce_ex__",
        "__init_subclass__",
        "gi_frame",
        "cr_frame",
        "f_globals",
        "f_locals",
        "f_builtins",
        "tb_frame",
    }
)


@dataclass
class SandboxResult:
    ok: bool
    stdout: str = ""
    result: Any = None
    out_image: Image.Image | None = None
    error: str | None = None
    error_code: str | None = None
    duration_ms: float = 0.0


def validate_sandbox_code(code: str) -> str | None:
    """Static AST pre-flight check rejecting disallowed imports, builtins, and dunder escapes."""
    if not code or not code.strip():
        return "Python code must not be empty."
    if len(code) > MAX_CODE_CHARS:
        return f"Python code exceeds maximum length ({len(code)} > {MAX_CODE_CHARS} chars)."
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        return f"SyntaxError at line {exc.lineno}: {exc.msg}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                top = name.split(".", 1)[0]
                if name not in ALLOWED_IMPORTS and top not in ALLOWED_IMPORTS:
                    return f"Import of module {name!r} is not permitted in read-only sandbox."
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            top = mod.split(".", 1)[0]
            if node.level and node.level > 0:
                return "Relative imports are not permitted in read-only sandbox."
            if mod not in ALLOWED_IMPORTS and top not in ALLOWED_IMPORTS:
                return f"Import from module {mod!r} is not permitted in read-only sandbox."
            for alias in node.names:
                if alias.name.startswith("_"):
                    return f"Import of private symbol {alias.name!r} is not permitted."
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRS or (node.attr.startswith("__") and node.attr.endswith("__")):
                return f"Access to restricted attribute {node.attr!r} is not permitted."
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_CALLS or node.id in FORBIDDEN_ATTRS:
                return f"Use of restricted identifier {node.id!r} is not permitted."
    return None


def _build_no_clock_datetime_module() -> types.ModuleType:
    """Return a drop-in `datetime` proxy allowing all date arithmetic while blocking host wall-clock reads."""
    _msg = (
        "Host wall clock is disabled in this sandbox (host time may differ from the device clock); "
        "infer or read the date from the device screen."
    )

    class _NoClockDate(datetime.date):
        @classmethod
        def today(cls) -> Any:
            raise RuntimeError(_msg)

    class _NoClockDateTime(datetime.datetime):
        @classmethod
        def today(cls) -> Any:
            raise RuntimeError(_msg)

        @classmethod
        def now(cls, tz: Any = None) -> Any:
            raise RuntimeError(_msg)

        @classmethod
        def utcnow(cls) -> Any:
            raise RuntimeError(_msg)

    mod = types.ModuleType("datetime")
    for attr in dir(datetime):
        if attr.startswith("__") and attr not in ("__all__", "__doc__"):
            continue
        setattr(mod, attr, getattr(datetime, attr))
    mod.date = _NoClockDate  # type: ignore[attr-defined]
    mod.datetime = _NoClockDateTime  # type: ignore[attr-defined]
    return mod


def _sandbox_worker(
    code: str,
    in_img_path: str,
    out_img_path: str,
    out_json_path: str,
    timeout_s: float,
    allow_host_clock: bool = True,
) -> None:
    """Entrypoint executed inside an isolated spawned child process."""
    # Scrub inherited environment secrets inside child before executing user code,
    # and cap BLAS/OpenMP thread pools to 1 so importing numpy on high-core Linux
    # machines does not burn multi-thread CPU seconds against RLIMIT_CPU.
    for k in list(os.environ.keys()):
        if k not in ("PATH", "LANG", "LC_ALL", "PYTHONNOUSERSITE"):
            os.environ.pop(k, None)
    for _thr_var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
        os.environ[_thr_var] = "1"

    try:
        import resource

        cpu_lim = max(2, int(math.ceil(timeout_s)) + 2)
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_lim, cpu_lim))
    except Exception:
        pass

    try:
        import numpy as np  # type: ignore[import-not-found]
    except Exception:
        np = None

    # Pre-warm CPython's internal stdlib modules needed by `datetime.strptime()` and
    # `datetime.strftime()` before installing `_safe_import`. CPython's C `datetime`
    # invokes the active frame's `__builtins__.__import__` for `_strptime` and `time`
    # on every call, while `validate_sandbox_code()` still blocks user code from
    # explicitly importing `_strptime` or `time`.
    _internal_stdlib: dict[str, Any] = {"time": time}
    try:
        import _strptime as _preloaded_strptime  # noqa: F401

        _internal_stdlib["_strptime"] = _preloaded_strptime
    except Exception:
        pass

    img: Image.Image | None = None
    if in_img_path:
        with Image.open(in_img_path) as raw_im:
            img = raw_im.convert("RGB")

    sandbox_datetime: Any = datetime if allow_host_clock else _build_no_clock_datetime_module()

    def _safe_import(name: str, globs: Any = None, locs: Any = None, fromlist: Any = (), level: int = 0) -> Any:
        if level != 0:
            raise ImportError("Relative imports are disabled in sandbox")
        if name == "datetime" and not allow_host_clock:
            return sandbox_datetime
        if name in _internal_stdlib:
            return _internal_stdlib[name]
        top = name.split(".", 1)[0]
        if name not in ALLOWED_IMPORTS and top not in ALLOWED_IMPORTS:
            raise ImportError(f"Module {name!r} is not allowed in sandbox")
        return _builtins.__import__(name, globs, locs, fromlist, 0)

    safe_builtins: dict[str, Any] = {
        k: getattr(_builtins, k)
        for k in (
            "abs", "all", "any", "ascii", "bin", "bool", "bytearray", "bytes",
            "callable", "chr", "complex", "dict", "divmod", "enumerate",
            "filter", "float", "format", "frozenset", "hash", "hex", "int",
            "isinstance", "issubclass", "iter", "len", "list", "map", "max",
            "min", "next", "oct", "ord", "pow", "print", "range", "repr",
            "reversed", "round", "set", "slice", "sorted", "str", "sum",
            "tuple", "type", "zip",
            "Exception", "ValueError", "TypeError", "KeyError", "IndexError",
            "ZeroDivisionError", "RuntimeError", "AssertionError", "StopIteration",
        )
    }
    safe_builtins["__import__"] = _safe_import

    def norm_to_px(x: float, y: float) -> tuple[int, int]:
        if img is None:
            raise ValueError("No screenshot is loaded (`img` is None).")
        w, h = img.size
        px = max(0, min(w - 1, int(round((float(x) / 1000.0) * (w - 1)))))
        py = max(0, min(h - 1, int(round((float(y) / 1000.0) * (h - 1)))))
        return (px, py)

    def px_to_norm(px: float, py: float) -> tuple[float, float]:
        if img is None:
            raise ValueError("No screenshot is loaded (`img` is None).")
        w, h = img.size
        nx = round((float(px) / max(1, w - 1)) * 1000.0, 1)
        ny = round((float(py) / max(1, h - 1)) * 1000.0, 1)
        return (nx, ny)

    def crop_norm(x0: float, y0: float, x1: float, y1: float, image: Image.Image | None = None) -> Image.Image:
        src = img if image is None else image
        if src is None:
            raise ValueError("No screenshot is loaded (`img` is None).")
        w, h = src.size
        px0 = max(0, min(w - 1, int(round((float(x0) / 1000.0) * w))))
        py0 = max(0, min(h - 1, int(round((float(y0) / 1000.0) * h))))
        px1 = max(px0 + 1, min(w, int(round((float(x1) / 1000.0) * w))))
        py1 = max(py0 + 1, min(h, int(round((float(y1) / 1000.0) * h))))
        return src.crop((px0, py0, px1, py1))

    def sample_rgb(x: float, y: float, radius: int = 2, image: Image.Image | None = None) -> tuple[int, int, int]:
        src = img if image is None else image
        if src is None:
            raise ValueError("No screenshot is loaded (`img` is None).")
        w, h = src.size
        px = max(0, min(w - 1, int(round((float(x) / 1000.0) * (w - 1)))))
        py = max(0, min(h - 1, int(round((float(y) / 1000.0) * (h - 1)))))
        r = max(0, int(radius))
        patch = src.crop((max(0, px - r), max(0, py - r), min(w, px + r + 1), min(h, py + r + 1)))
        med = ImageStat.Stat(patch).median
        return (int(round(med[0])), int(round(med[1])), int(round(med[2])))

    def sample_hex(x: float, y: float, radius: int = 2, image: Image.Image | None = None) -> str:
        r, g, b = sample_rgb(x, y, radius=radius, image=image)
        return f"#{r:02x}{g:02x}{b:02x}"

    def rgb_distance(c1: Any, c2: Any) -> float:
        r1, g1, b1 = (float(c1[0]), float(c1[1]), float(c1[2]))
        r2, g2, b2 = (float(c2[0]), float(c2[1]), float(c2[2]))
        rmean = 0.5 * (r1 + r2)
        dr, dg, db = r1 - r2, g1 - g2, b1 - b2
        return math.sqrt((2.0 + rmean / 256.0) * dr * dr + 4.0 * dg * dg + (2.0 + (255.0 - rmean) / 256.0) * db * db)

    stdout_buf = io.StringIO()
    old_stdout = sys.stdout
    sys.stdout = stdout_buf

    env: dict[str, Any] = {
        "__builtins__": safe_builtins,
        "img": img,
        "norm_to_px": norm_to_px,
        "px_to_norm": px_to_norm,
        "crop_norm": crop_norm,
        "sample_rgb": sample_rgb,
        "sample_hex": sample_hex,
        "rgb_distance": rgb_distance,
        "math": math,
        "statistics": statistics,
        "re": re,
        "json": json,
        "datetime": sandbox_datetime,
        "calendar": calendar,
        "colorsys": colorsys,
        "collections": collections,
        "itertools": itertools,
        "Decimal": Decimal,
        "Image": Image,
        "ImageDraw": ImageDraw,
        "ImageStat": ImageStat,
        "ImageChops": ImageChops,
        "ImageFilter": ImageFilter,
        "ImageOps": ImageOps,
    }
    if np is not None:
        env["np"] = np

    err_msg: str | None = None
    try:
        exec(compile(code, "<toco_python>", "exec"), env, env)
    except Exception:
        err_msg = traceback.format_exc(limit=6)
    finally:
        sys.stdout = old_stdout

    has_out_img = False
    out_img = env.get("out_img")
    if isinstance(out_img, Image.Image):
        out_img.convert("RGB").save(out_img_path, format="PNG")
        has_out_img = True

    def _to_jsonable(val: Any, depth: int = 0) -> Any:
        if depth > 6:
            return repr(val)
        if val is None or isinstance(val, (bool, int, float, str)):
            return val
        if isinstance(val, Decimal):
            return float(val)
        if isinstance(val, (list, tuple)):
            return [_to_jsonable(v, depth + 1) for v in val[:200]]
        if isinstance(val, dict):
            return {str(k): _to_jsonable(v, depth + 1) for k, v in list(val.items())[:200]}
        if np is not None and isinstance(val, np.generic):
            return val.item()
        if np is not None and isinstance(val, np.ndarray):
            return _to_jsonable(val.tolist(), depth + 1)
        return repr(val)

    payload = {
        "ok": err_msg is None,
        "stdout": stdout_buf.getvalue(),
        "result": _to_jsonable(env.get("result")) if "result" in env else None,
        "has_out_img": has_out_img,
        "error": err_msg,
    }
    Path(out_json_path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def execute_python_sandbox(
    code: str,
    *,
    image: Image.Image | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    allow_host_clock: bool = True,
) -> SandboxResult:
    """Execute read-only Python `code` in an isolated spawned process with optional lossless `image`."""
    t0 = time.perf_counter()
    eff_timeout = max(0.5, min(MAX_TIMEOUT_S, float(timeout_s)))

    validation_err = validate_sandbox_code(code)
    if validation_err is not None:
        return SandboxResult(
            ok=False,
            error=validation_err,
            error_code="sandbox_policy_violation",
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

    with tempfile.TemporaryDirectory(prefix="toco_py_") as tmpdir:
        tmp_path = Path(tmpdir)
        img_arg = ""
        if image is not None:
            in_img_file = tmp_path / "input.png"
            image.convert("RGB").save(in_img_file, format="PNG")
            img_arg = str(in_img_file)

        out_img_file = tmp_path / "output.png"
        out_json_file = tmp_path / "result.json"

        ctx = multiprocessing.get_context("spawn")
        proc = ctx.Process(
            target=_sandbox_worker,
            args=(code, img_arg, str(out_img_file), str(out_json_file), eff_timeout, bool(allow_host_clock)),
            daemon=True,
        )
        proc.start()
        proc.join(timeout=eff_timeout)

        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=0.5)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=0.5)
            return SandboxResult(
                ok=False,
                error=f"Python sandbox execution timed out after {eff_timeout:.1f}s.",
                error_code="sandbox_timeout",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if proc.exitcode != 0 or not out_json_file.is_file():
            # On POSIX, RLIMIT_CPU may terminate the child with SIGXCPU (-24)
            # slightly before proc.join() returns; classify that as timeout.
            sigxcpu = getattr(__import__("signal"), "SIGXCPU", None)
            if sigxcpu is not None and proc.exitcode == -int(sigxcpu):
                return SandboxResult(
                    ok=False,
                    error=f"Python sandbox CPU limit exceeded after {eff_timeout:.1f}s.",
                    error_code="sandbox_timeout",
                    duration_ms=dur_ms,
                )
            return SandboxResult(
                ok=False,
                error=f"Sandbox process exited abnormally (exitcode={proc.exitcode}).",
                error_code="sandbox_runtime_error",
                duration_ms=dur_ms,
            )

        try:
            parsed = json.loads(out_json_file.read_text(encoding="utf-8"))
        except ValueError:
            return SandboxResult(
                ok=False,
                error="Invalid sandbox JSON payload.",
                error_code="sandbox_protocol_error",
                duration_ms=dur_ms,
            )

        stdout_str = str(parsed.get("stdout") or "")
        if len(stdout_str) > MAX_STDOUT_CHARS:
            stdout_str = stdout_str[:MAX_STDOUT_CHARS] + "\n...[stdout truncated]"

        out_image: Image.Image | None = None
        if parsed.get("has_out_img") and out_img_file.is_file():
            with Image.open(out_img_file) as im_out:
                out_image = im_out.convert("RGB").copy()

        if not parsed.get("ok"):
            return SandboxResult(
                ok=False,
                stdout=stdout_str,
                result=parsed.get("result"),
                out_image=out_image,
                error=str(parsed.get("error") or "Execution failed"),
                error_code="sandbox_execution_error",
                duration_ms=dur_ms,
            )

        return SandboxResult(
            ok=True,
            stdout=stdout_str,
            result=parsed.get("result"),
            out_image=out_image,
            duration_ms=dur_ms,
        )
