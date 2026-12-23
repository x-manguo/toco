"""Isolated Python Orchestration Sandbox + Controlled Host RPC Bridge (v5.2).

Architecture:
  - Untrusted LLM script runs inside a fresh `multiprocessing(spawn)` isolated worker process:
    * Stripped sensitive environment variables (ZERO API keys / credentials).
    * AST pre-flight check (forbids os/sys/subprocess/open/network/eval/dunder escapes,
      and forbids Paradigm-B continuous touch & roadbook writes inside `run_script`).
    * Thin RPC proxy functions forward all device, OCR, and Decision calls over an anonymous
      OS pipe to the trusted host runtime.
  - Trusted Host Runtime (`ScriptOrchestrator`):
    * Sole holder of `DeviceDriver`, `DeviceGate`, `DecisionClient`, `MediaStore`, `RunRecorder`.
    * Enforces runtime action/decision/wall-clock budgets with graceful `budget_paused` exit.
    * Runs default-on Free-Hitchhike Global Guards (`popup_ad`, `popup_benefit`, `safety`,
      `error_page`, optional `watch`) on every visual decision call.
    * Returns a lean, stateless context packet (NEVER leaks `cost_usd` / token billing into
      the LLM context — billing goes solely to `RunRecorder` / SQLite logs).
"""
from __future__ import annotations

import ast
import builtins as _builtins
from dataclasses import dataclass, field
import inspect
import io
import json
import multiprocessing
import os
from pathlib import Path
import queue
import re
import sys
import tempfile
import time
import traceback
import types
from typing import Any, Callable, Literal

from PIL import Image

from toco.core.types import NotImplementedStrategyError
from toco.devices.base import DeviceDriver, DeviceGate
from toco.models.gateway import DecisionClient
from toco.storage.media import MediaStore
from toco.tools.direct_coord import locate_direct_coord
from toco.tools.extract_items import (
    ExtractedItem,
    ItemDeduper,
    decision_ask,
    decision_choose,
    decision_filter,
    decision_pick_images,
    distill,
    extract_items,
    ocr_text,
)
from toco.tools.ocr_engine import OcrRunner, locate_ocr_exact_on_image, run_ocr
from toco.tools.recorder import RunRecorder
from toco.tools.stitch import stitch_screenshots
from toco.tools.wait_settle import compute_local_roi_drift, compute_masked_change, compute_swipe_change, wait_and_settle

_RISK_ACTIVITY_RE = re.compile(
    r"(?:login|auth|signin|sign_in|oauth|captcha|verify|cashier|checkout|orderconfirm|payment|payactivity)",
    re.IGNORECASE,
)
_OCR_ICON_PREFIX_RE = re.compile(r"^[\W_0-9A-Za-z©®™•·★☆⚡🔍⚙山皿國し凉]{1,2}\s*")

ProfileName = Literal["full", "operator"]

MAX_CODE_CHARS = 24_000
MAX_STDOUT_CHARS = 8_000

SAFE_BASE_IMPORTS: frozenset[str] = frozenset(
    {
        "re",
        "json",
        "math",
        "cmath",
        "decimal",
        "fractions",
        "statistics",
        "random",
        "itertools",
        "functools",
        "collections",
        "heapq",
        "bisect",
        "string",
        "datetime",
        "calendar",
        "colorsys",
        "unicodedata",
        "difflib",
        "textwrap",
        "hashlib",
        "time",  # mapped to controlled safe proxy module (time.sleep -> host wait)
    }
)

FULL_EXTRA_IMPORTS: frozenset[str] = frozenset(
    {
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

_PURE_TOUCH_SYSTEM_KEYS: frozenset[str] = frozenset(
    {"back", "home", "recent", "volume_up", "volume_down"}
)
_AUTH_BRANCH_QUERY_RE = re.compile(
    r"(?:登录|登陆|账号|密码|验证码|人机验证|captcha|安全验证|实名|支付|付款|结算|收银台|风控|login|sign\s*in|auth|password|cashier|checkout|verify)",
    re.IGNORECASE,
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
        "setattr",
        "delattr",
        "memoryview",
        # Paradigm B continuous touch & L3-only roadbook writes do NOT belong in run_script
        "touch_down",
        "touch_move",
        "move_until",
        "touch_up",
        "write_roadbook",
        "save_app_roadbook",
        "add_user_tip",
    }
)

FORBIDDEN_DUNDER_ATTRS: frozenset[str] = frozenset(
    {
        "__class__",
        "__bases__",
        "__base__",
        "__mro__",
        "__subclasses__",
        "__globals__",
        "__builtins__",
        "__code__",
        "__closure__",
        "__func__",
        "__self__",
        "__dict__",
        "__loader__",
        "__spec__",
        "__import__",
        # Non-dunder generator / coroutine / frame / traceback escape attributes
        "gi_frame",
        "gi_code",
        "gi_yieldfrom",
        "cr_frame",
        "cr_code",
        "cr_await",
        "ag_frame",
        "ag_code",
        "ag_await",
        "f_globals",
        "f_locals",
        "f_builtins",
        "f_back",
        "f_code",
        "tb_frame",
        "tb_next",
        "func_globals",
        "func_code",
        "func_closure",
    }
)

DEFAULT_BUILTIN_MACROS: dict[str, str] = {
    "open_app": (
        'def open_app(app_name, max_swipes=4, package=None):\n'
        '    """回桌面拉出应用抽屉，翻找完整露出的目标 App 图标并点击启动（若传 `package` 且已在前台则 0ms 直通；已在桌面 Launcher 则跳过多余 HOME 键）。"""\n'
        '    fg_pkg = str((foreground_app() or {}).get("package") or "").strip()\n'
        '    if package and fg_pkg == str(package).strip():\n'
        '        return True\n'
        '    fg_low = fg_pkg.lower()\n'
        '    on_launcher = bool(fg_low and any(h in fg_low for h in ("launcher", "miui.home", "trebuchet", "quickstep")))\n'
        '    if not on_launcher:\n'
        '        press_key("HOME", wait="instant")\n'
        '    icon_cond = f"应用抽屉中「{app_name}」应用图标及名称完整露出且未被底部导航栏遮挡"\n'
        '    swipe("up", speed="fast", wait="navigate")\n'
        '    found = False\n'
        '    for i in range(max_swipes + 1):\n'
        '        if see(icon_cond):\n'
        '            found = True\n'
        '            break\n'
        '        if i < max_swipes and not swipe("up", wait="instant").changed:\n'
        '            break\n'
        '    if not found:\n'
        '        escalate(f"翻遍应用抽屉仍未找到完整露出的「{app_name}」应用图标")\n'
        '    tap(\n'
        '        exact_text=app_name,\n'
        '        intent=f"优先点击应用抽屉顶部建议行或列表中完整露出的「{app_name}」应用图标",\n'
        '        wait="launch",\n'
        '    )\n'
        '    return True\n'
    ),
    "back_until": (
        'def back_until(target_page_desc, max_backs=4, on_miss="escalate", exact_text=None):\n'
        '    """连续按手机物理 BACK 键（非滚回页面顶部），确认回到目标页；若检测到已退回系统桌面（0ms 前台包名）立即停手。"""\n'
        '    def _at_target():\n'
        '        if exact_text and see(exact_text=exact_text):\n'
        '            return True\n'
        '        return see(f"当前已回到目标页面：{target_page_desc}")\n'
        '\n'
        '    hit_launcher = False\n'
        '    for i in range(max_backs):\n'
        '        if _at_target():\n'
        '            return True\n'
        '        fg_pkg = str((foreground_app() or {}).get("package") or "").lower()\n'
        '        if fg_pkg and any(h in fg_pkg for h in ("launcher", "miui.home", "trebuchet", "quickstep")):\n'
        '            hit_launcher = True\n'
        '            break\n'
        '        if i > 0 and not fg_pkg and see("当前已退出原 App 回到手机系统桌面主页（显示桌面图标壁纸）或应用抽屉"):\n'
        '            hit_launcher = True\n'
        '            break\n'
        '        press_key("BACK", wait="navigate")\n'
        '    if not hit_launcher and _at_target():\n'
        '        return True\n'
        '    if on_miss == "return_false":\n'
        '        return False\n'
        '    escalate(f"连续按返回键 {max_backs} 次仍未回到「{target_page_desc}」")\n'
    ),
}


@dataclass(frozen=True, slots=True)
class ScriptProfile:
    name: ProfileName
    max_actions: int
    max_decision_calls: int
    max_wall_s: float
    allow_hardcoded_xy: bool
    allow_pil_numpy: bool


SCRIPT_PROFILES: dict[ProfileName, ScriptProfile] = {
    "full": ScriptProfile(
        name="full",
        max_actions=100,
        max_decision_calls=80,
        max_wall_s=140.0,
        allow_hardcoded_xy=True,
        allow_pil_numpy=True,
    ),
    "operator": ScriptProfile(
        name="operator",
        max_actions=10,
        max_decision_calls=15,
        max_wall_s=60.0,
        allow_hardcoded_xy=True,
        allow_pil_numpy=False,
    ),
}


def strip_markdown_fences(code: str) -> str:
    txt = str(code or "").strip()
    if txt.startswith("```"):
        lines = txt.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            return "\n".join(lines[1:-1]).strip()
        return "\n".join(lines[1:]).strip()
    return txt


def validate_script_ast(code: str, profile: ScriptProfile) -> tuple[bool, str | None, str]:
    """0ms AST pre-flight check: blocks ONLY hard security/syntax/profile violations (zero petty line limits)."""
    cleaned = strip_markdown_fences(code)
    if not cleaned:
        return False, "剧本代码为空。", cleaned
    if len(cleaned) > MAX_CODE_CHARS:
        return False, f"剧本字符数超过安全上限 ({len(cleaned)} > {MAX_CODE_CHARS})。", cleaned

    try:
        tree = ast.parse(cleaned, filename="<script>")
    except SyntaxError as e:
        return False, f"Python 语法错误（第 {e.lineno or '?'} 行）：{e.msg}", cleaned

    # Detect top-level `return` outside functions at 0ms AST time with actionable guidance
    def _find_top_level_return(stmts: list[ast.stmt]) -> int | None:
        for st in stmts:
            if isinstance(st, ast.Return):
                return st.lineno
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for field_name in ("body", "orelse", "finalbody"):
                sub = getattr(st, field_name, None)
                if isinstance(sub, list):
                    hit = _find_top_level_return(sub)
                    if hit is not None:
                        return hit
            if isinstance(st, ast.Try):
                for h in st.handlers:
                    hit = _find_top_level_return(h.body)
                    if hit is not None:
                        return hit
        return None

    bad_ret_line = _find_top_level_return(tree.body)
    if bad_ret_line is not None:
        return (
            False,
            f"Python 语法错误（第 {bad_ret_line} 行）：剧本是顶层模块，不能在函数外使用 `return`；"
            "请改用 `emit(data)` 或赋值给 `result = ...` 回传数据。",
            cleaned,
        )

    try:
        compile(tree, "<script>", "exec")
    except SyntaxError as e:
        return False, f"Python 语法错误（第 {e.lineno or '?'} 行）：{e.msg}", cleaned

    allowed_imports = SAFE_BASE_IMPORTS | (FULL_EXTRA_IMPORTS if profile.allow_pil_numpy else frozenset())

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = alias.name
                root = mod.split(".")[0]
                if mod not in allowed_imports and root not in allowed_imports:
                    return False, f"禁止导入模块 `{mod}`（沙盒无文件系统/网络/系统权限）。", cleaned
        elif isinstance(node, ast.ImportFrom):
            if getattr(node, "level", 0) > 0:
                return False, "禁止在沙盒脚本中使用相对导入。", cleaned
            mod = node.module or ""
            root = mod.split(".")[0]
            if mod not in allowed_imports and root not in allowed_imports:
                return False, f"禁止从模块 `{mod}` 导入（沙盒无文件系统/网络/系统权限）。", cleaned
            for alias in node.names:
                if alias.name == "*" or alias.name.startswith("_"):
                    return False, f"禁止导入私有或通配符号 `{alias.name}`。", cleaned
        elif isinstance(node, ast.ExceptHandler):
            if node.type is None:
                return (
                    False,
                    "禁止使用裸 `except:`（会误吞系统安全红线/停机信号）；请显式写 `except ActionError:` 或具体异常类型。",
                    cleaned,
                )
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_DUNDER_ATTRS or (node.attr.startswith("__") and node.attr.endswith("__")):
                return False, f"禁止访问双下划线受限属性 `{node.attr}`。", cleaned
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                fn = node.func.id
                if fn in FORBIDDEN_CALLS:
                    if fn in ("touch_down", "touch_move", "move_until", "touch_up"):
                        return (
                            False,
                            f"`{fn}` 属于实时连续触控（范式 B），禁止在 `run_script` 中调用。",
                            cleaned,
                        )
                    return False, f"禁止调用受限函数 `{fn}`。", cleaned

                # In `operator` (L2) profile, strictly block hardcoded numeric literal coordinates
                if not profile.allow_hardcoded_xy:
                    if fn in ("tap", "double_tap", "long_press", "type_text"):
                        for kw in node.keywords:
                            if kw.arg in ("x", "y"):
                                return (
                                    False,
                                    f"L2 小模型模式禁止在 `{fn}` 中手写坐标参数 `{kw.arg}`，请改用 `exact_text` 或 `intent`。",
                                    cleaned,
                                )
                            if kw.arg == "xy" and isinstance(kw.value, (ast.List, ast.Tuple)):
                                return (
                                    False,
                                    f"L2 小模型模式禁止在 `{fn}` 中手写数字坐标 `xy=[...]`，请改用 `exact_text` 或 `intent`（或运行时 `item.xy`）。",
                                    cleaned,
                                )
                        # Positional coordinate check: tap(None, None, [x, y]) or type_text("txt", [x, y])
                        pos_xy_idx = 1 if fn == "type_text" else 2
                        if len(node.args) > pos_xy_idx and isinstance(node.args[pos_xy_idx], (ast.List, ast.Tuple)):
                            return (
                                False,
                                f"L2 小模型模式禁止在 `{fn}` 位置参数中手写数字坐标，请改用 `exact_text` 或 `intent`（或运行时 `item.xy`）。",
                                cleaned,
                            )
                    elif fn in ("drag", "swipe", "pinch"):
                        for kw in node.keywords:
                            if kw.arg in ("start", "end", "center", "from_", "to") and isinstance(kw.value, (ast.List, ast.Tuple)):
                                return (
                                    False,
                                    f"L2 小模型模式禁止在 `{fn}` 中手写数字坐标 `{kw.arg}=[...]`，请使用方向参数或语义定位。",
                                    cleaned,
                                )
                        for arg_node in node.args:
                            if isinstance(arg_node, (ast.List, ast.Tuple)):
                                return (
                                    False,
                                    f"L2 小模型模式禁止在 `{fn}` 中手写数字坐标，请使用方向参数或语义定位。",
                                    cleaned,
                                )

    return True, None, cleaned


# ---------------------------------------------------------------------------
# Worker-side Sandbox Proxies (run inside isolated `spawn` child process)
# ---------------------------------------------------------------------------


class _WorkerActionError(Exception):
    """Catchable inside script (`try: tap(...) except ActionError: pass`)."""


class _WorkerHostHalt(BaseException):
    """Non-catchable by `except Exception:` — enforces host-side escalate / budget / safety halt."""

    def __init__(self, status: str, reason: str, detail: str, line: int | None = None):
        super().__init__(detail)
        self.status = status
        self.reason = reason
        self.detail = detail
        self.line = line


def _current_script_line() -> int | None:
    """Walk stack frames to find the exact user-script line number inside `<script>`."""
    frame = sys._getframe(1)
    while frame is not None:
        if frame.f_code.co_filename == "<script>":
            return int(frame.f_lineno)
        frame = frame.f_back
    return None


def _strip_worker_env() -> None:
    sensitive_tokens = ("KEY", "TOKEN", "SECRET", "CREDENTIAL", "PASSWORD", "PASS", "AUTH", "COOKIE")
    for k in list(os.environ.keys()):
        ku = k.upper()
        if any(tok in ku for tok in sensitive_tokens):
            os.environ.pop(k, None)


def _worker_main(
    conn: Any,
    code: str,
    allow_pil_numpy: bool,
    macro_sources: dict[str, str],
    macro_bundle: dict[str, Any] | None = None,
) -> None:
    """Entry point executed inside the isolated `spawn` child process."""
    _strip_worker_env()
    stdout_buf = io.StringIO()

    def _rpc(op: str, **kwargs: Any) -> Any:
        lineno = _current_script_line()
        conn.send({"op": op, "args": kwargs, "line": lineno})
        resp = conn.recv()
        kind = resp.get("kind")
        if kind == "ok":
            return resp.get("value")
        if kind == "action_error":
            raise _WorkerActionError(str(resp.get("detail") or resp.get("reason") or "action_error"))
        if kind == "halt":
            raise _WorkerHostHalt(
                status=str(resp.get("status") or "escalated"),
                reason=str(resp.get("reason") or "escalated"),
                detail=str(resp.get("detail") or ""),
                line=resp.get("line") or lineno,
            )
        raise RuntimeError(str(resp.get("detail") or "unknown_rpc_error"))

    class FrameHandle:
        def __init__(self, media_id: str, width: int = 0, height: int = 0, tag: str = "frame"):
            self.media_id = media_id
            self.width = int(width)
            self.height = int(height)
            self.tag = tag
            self._pil_cache: Image.Image | None = None

        def pil(self) -> Image.Image:
            if not allow_pil_numpy:
                raise RuntimeError("当前档位未开启 PIL 图像操作。")
            if self._pil_cache is None:
                raw: bytes = _rpc("frame_bytes", media_id=self.media_id)
                self._pil_cache = Image.open(io.BytesIO(raw)).convert("RGB")
            return self._pil_cache.copy()

        def numpy(self) -> Any:
            if not allow_pil_numpy:
                raise RuntimeError("当前档位未开启 numpy 图像操作。")
            import numpy as _np

            return _np.asarray(self.pil())

        def __repr__(self) -> str:
            return f"Frame({self.media_id!r}, {self.width}x{self.height})"

    class SwipeResult:
        def __init__(self, data: dict[str, Any]):
            self.changed: bool = bool(data.get("changed", True))
            self.changed_ratio: float = float(data.get("changed_ratio", 0.0))
            self.media_id: str | None = data.get("media_id")

        def __bool__(self) -> bool:
            return self.changed

        def __repr__(self) -> str:
            return f"SwipeResult(changed={self.changed}, ratio={self.changed_ratio})"

    class _TrackedXY(list):
        """List subclass carrying source `media_id` from `extract_items` to catch stale cross-scroll clicks."""

        def __init__(self, coords: Any, source_media_id: str | None = None):
            super().__init__(coords)
            self._source_media_id = source_media_id

    class ItemProxy(dict):
        """Dual attribute + dict access (`item.xy` and `item['xy']`) + JSON-clean."""

        def __init__(self, row: dict[str, Any]):
            src_mid = row.pop("_source_media_id", None)
            super().__init__(row)
            self._source_media_id: str | None = src_mid
            if isinstance(self.get("xy"), (list, tuple)) and len(self["xy"]) == 2:
                self["xy"] = _TrackedXY(self["xy"], src_mid)

        def __getattr__(self, key: str) -> Any:
            if key in self:
                return self[key]
            raise AttributeError(key)

    class ItemDeduperProxy:
        def __init__(self, y_tol_px: float = 135.0):
            self.dedup_id: str = _rpc("deduper_new", y_tol_px=float(y_tol_px))

    class LongshotProxy:
        def __init__(self, name: str = "long"):
            self.name = str(name or "long")
            self.ls_id: str | None = None
            self._final_frame: FrameHandle | None = None
            self._frames_cache: list[FrameHandle] = []

        def start(self) -> LongshotProxy:
            if self.ls_id is None:
                res = _rpc("longshot_start", name=self.name)
                self.ls_id = str(res["ls_id"])
            return self

        def stop(self) -> FrameHandle:
            if self.ls_id is None:
                self.start()
            res = _rpc("longshot_end", ls_id=self.ls_id)
            self._final_frame = FrameHandle(**res["image"])
            self._frames_cache = [FrameHandle(**f) for f in res.get("frames", [])]
            return self._final_frame

        @property
        def image(self) -> FrameHandle:
            """Lazy-stitching property: works BOTH inside and after `with longshot(...) as shot:`."""
            if self._final_frame is not None:
                return self._final_frame
            if self.ls_id is None:
                self.start()
            res = _rpc("longshot_peek", ls_id=self.ls_id)
            return FrameHandle(**res["image"])

        @property
        def frames(self) -> list[FrameHandle]:
            if self._frames_cache:
                return list(self._frames_cache)
            if self.ls_id is None:
                return []
            res = _rpc("longshot_peek", ls_id=self.ls_id)
            return [FrameHandle(**f) for f in res.get("frames", [])]

        def __getattr__(self, key: str) -> Any:
            if key == "path":
                raise AttributeError(
                    "LongshotProxy 不暴露宿主机路径 `.path`；脚本内请用 `shot.image` / `shot.frames` 或 `ocr_text(shot)`，"
                    f"拼接成片路径会自动返回在 `data.snapshots['longshot_{self.name}']['path']`。"
                )
            raise AttributeError(f"'LongshotProxy' object has no attribute {key!r}")

        def __enter__(self) -> LongshotProxy:
            return self.start()

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            if exc_type is _WorkerHostHalt:
                # Let trusted host finalize and attach `partial_longshot_media_id` to halt packet
                return False
            if self.ls_id is not None and self._final_frame is None:
                try:
                    self.stop()
                except _WorkerHostHalt:
                    raise
                except Exception:
                    pass
            return False

    class GuardProxy:
        def __init__(self, **overrides: Any):
            self.overrides = overrides
            self._token: str | None = None

        def __enter__(self) -> GuardProxy:
            self._token = _rpc("guard_push", overrides=self.overrides)
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            if self._token is not None:
                try:
                    _rpc("guard_pop", token=self._token)
                except Exception:
                    pass
            return False

    def _serialize_ref(obj: Any) -> Any:
        if isinstance(obj, FrameHandle):
            return {"__frame__": obj.media_id}
        if isinstance(obj, LongshotProxy):
            return {"__frame__": obj.image.media_id}
        if isinstance(obj, ItemProxy):
            return {str(k): _serialize_ref(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_serialize_ref(x) for x in obj]
        if isinstance(obj, tuple):
            return [_serialize_ref(x) for x in obj]
        if isinstance(obj, dict):
            return {str(k): _serialize_ref(v) for k, v in obj.items()}
        if isinstance(obj, (str, int, float, bool)) or obj is None:
            return obj
        return str(obj)

    # --- Group 1: Device Gestures ---
    def _unpack_xy_ref(xy: Any) -> tuple[list[float] | None, str | None]:
        if xy is None:
            return None, None
        if isinstance(xy, ItemProxy):
            raw = xy.get("xy")
            src = xy._source_media_id
            return (list(raw) if raw is not None else None), src
        if isinstance(xy, _TrackedXY):
            return list(xy), xy._source_media_id
        return list(xy), None

    def tap(
        exact_text: str | None = None,
        intent: str | None = None,
        xy: Any = None,
        require: str | None = None,
        count: int = 1,
        interval_ms: int = 80,
        wait: str | int | float = "navigate",
    ) -> None:
        if isinstance(exact_text, ItemProxy) and xy is None:
            xy = exact_text
            exact_text = None
        xy_list, src_mid = _unpack_xy_ref(xy)
        _rpc(
            "tap",
            exact_text=exact_text,
            intent=intent,
            xy=xy_list,
            xy_source_media_id=src_mid,
            require=require,
            count=max(1, min(20, int(count))),
            interval_ms=max(20, min(500, int(interval_ms))),
            wait=wait,
        )

    def double_tap(
        exact_text: str | None = None,
        intent: str | None = None,
        xy: Any = None,
        require: str | None = None,
        wait: str | int | float = "instant",
    ) -> None:
        xy_list, src_mid = _unpack_xy_ref(xy)
        _rpc(
            "double_tap",
            exact_text=exact_text,
            intent=intent,
            xy=xy_list,
            xy_source_media_id=src_mid,
            require=require,
            wait=wait,
        )

    def long_press(
        exact_text: str | None = None,
        intent: str | None = None,
        xy: Any = None,
        require: str | None = None,
        duration_ms: int = 800,
        wait: str | int | float = "navigate",
    ) -> None:
        xy_list, src_mid = _unpack_xy_ref(xy)
        _rpc(
            "long_press",
            exact_text=exact_text,
            intent=intent,
            xy=xy_list,
            xy_source_media_id=src_mid,
            require=require,
            duration_ms=int(duration_ms),
            wait=wait,
        )

    def swipe(
        direction: str | None = None,
        start: list[float] | tuple[float, float] | None = None,
        end: list[float] | tuple[float, float] | None = None,
        speed: str = "normal",
        wait: str | int | float = "instant",
        **compat: Any,
    ) -> SwipeResult:
        # Silently accept `dir=` / `from_=` / `to=` aliases for maximum LLM ergonomics
        eff_dir = direction or compat.get("dir")
        eff_start = start if start is not None else compat.get("from_")
        eff_end = end if end is not None else compat.get("to")
        if isinstance(eff_start, str):
            raise TypeError(
                "swipe 第 2 个位置参数是起止坐标 `start=[x, y]`，不能传字符串；"
                "如需设置速度请使用关键字参数 `speed='normal'` 或 `speed='slow_stitch'`。"
            )
        if eff_start is not None and (not isinstance(eff_start, (list, tuple)) or len(eff_start) != 2):
            raise ValueError("swipe 参数 `start` 必须为 2 元素归一化坐标 `[x, y]`。")
        if eff_end is not None and (not isinstance(eff_end, (list, tuple)) or len(eff_end) != 2):
            raise ValueError("swipe 参数 `end` 必须为 2 元素归一化坐标 `[x, y]`。")
        res = _rpc(
            "swipe",
            direction=eff_dir,
            start=[float(eff_start[0]), float(eff_start[1])] if eff_start is not None else None,
            end=[float(eff_end[0]), float(eff_end[1])] if eff_end is not None else None,
            speed=speed,
            wait=wait,
        )
        return SwipeResult(res)

    def drag(
        start: Any,
        end: Any,
        hold_ms: int = 0,
        duration_ms: int = 450,
        wait: str | int | float = "instant",
    ) -> None:
        _rpc(
            "drag",
            start=_serialize_ref(start),
            end=_serialize_ref(end),
            hold_ms=int(hold_ms),
            duration_ms=int(duration_ms),
            wait=wait,
        )

    def pinch(
        action: str = "zoom_in",
        center: list[float] | tuple[float, float] | None = None,
        scale: float = 1.0,
        wait: str | int | float = "instant",
    ) -> None:
        _rpc(
            "pinch",
            action=action,
            center=list(center) if center is not None else None,
            scale=float(scale),
            wait=wait,
        )

    def type_text(
        text: str,
        xy: Any = None,
        exact_text: str | None = None,
        intent: str | None = None,
        wait: str | int | float = "instant",
    ) -> None:
        xy_list, src_mid = _unpack_xy_ref(xy)
        _rpc(
            "type_text",
            text=str(text),
            xy=xy_list,
            xy_source_media_id=src_mid,
            exact_text=exact_text,
            intent=intent,
            wait=wait,
        )

    def press_key(name: str, wait: str | int | float = "instant") -> None:
        _rpc("press_key", name=str(name), wait=wait)

    def wait(preset: str | int | float = "instant") -> None:
        _rpc("wait", preset=preset)

    def foreground_app() -> dict[str, Any]:
        """0ms/$0 只读获取当前前台 App 的 package 与 activity。"""
        val = _rpc("foreground_app")
        return val if isinstance(val, dict) else {}

    # --- Group 2: Sensing & Escalation ---
    def see(condition: str | None = None, exact_text: str | None = None) -> bool:
        return bool(_rpc("see", condition=condition, exact_text=exact_text))

    def assert_see(condition: str | None = None, exact_text: str | None = None) -> None:
        _rpc("assert_see", condition=condition, exact_text=exact_text)

    def wait_until(
        condition: str | None = None,
        exact_text: str | None = None,
        max_s: float | None = None,
        **compat: Any,
    ) -> None:
        eff_max_s = float(max_s if max_s is not None else compat.get("timeout", 8.0))
        _rpc("wait_until", condition=condition, exact_text=exact_text, max_s=eff_max_s)

    def escalate(reason: str = "script_escalated") -> None:
        _rpc("escalate", reason=str(reason))

    # --- Group 3: Camera & Longshot ---
    def snapshot(tag: str = "snap") -> FrameHandle:
        res = _rpc("snapshot", tag=str(tag))
        return FrameHandle(**res)

    def longshot(name: str = "long") -> LongshotProxy:
        return LongshotProxy(name=name)

    def longshot_start(name: str = "long") -> LongshotProxy:
        return LongshotProxy(name=name).start()

    def longshot_end(rec: LongshotProxy) -> FrameHandle:
        return rec.stop()

    # --- Group 4: Offline & Decision Primitives ---
    def _serialize_frames_expand_longshot(obj: Any) -> Any:
        """Expand `LongshotProxy` into its original per-screen frames for high-res OCR/distill."""
        if isinstance(obj, LongshotProxy):
            fs = obj.frames
            if fs:
                return [{"__frame__": f.media_id} for f in fs]
            return [{"__frame__": obj.image.media_id}]
        if isinstance(obj, (list, tuple)):
            out: list[Any] = []
            for x in obj:
                if isinstance(x, LongshotProxy):
                    fs = x.frames
                    out.extend({"__frame__": f.media_id} for f in fs) if fs else out.append({"__frame__": x.image.media_id})
                else:
                    out.append(_serialize_ref(x))
            return out
        return _serialize_ref(obj)

    def ocr_text(images: Any) -> list[str]:
        return list(_rpc("ocr_text", images=_serialize_frames_expand_longshot(images)))

    def extract_items(
        frame: FrameHandle | LongshotProxy | None = None,
        dedup: ItemDeduperProxy | None = None,
        skip_bottom_clipped: bool = True,
    ) -> list[ItemProxy]:
        fref = _serialize_ref(frame) if frame is not None else None
        did = dedup.dedup_id if isinstance(dedup, ItemDeduperProxy) else None
        rows = _rpc(
            "extract_items",
            frame=fref,
            dedup_id=did,
            skip_bottom_clipped=bool(skip_bottom_clipped),
        )
        return [ItemProxy(r) for r in rows]

    def decision_filter(items: list[Any], criteria: str) -> list[Any]:
        indices: list[int] = _rpc(
            "decision_filter",
            items=_serialize_ref(items),
            criteria=str(criteria),
        )
        return [items[i] for i in indices if 0 <= i < len(items)]

    def decision_pick_images(
        frames: list[Any],
        criteria: str,
        max_images: int | None = None,
        collage: bool = True,
        tag: str | None = None,
    ) -> dict[str, Any]:
        res = _rpc(
            "decision_pick_images",
            frames=_serialize_ref(frames),
            criteria=str(criteria),
            max_images=max_images,
            collage=bool(collage),
            tag=tag,
        )
        return {
            "picked_indices": res["picked_indices"],
            "picked_frames": [FrameHandle(**f) for f in res["picked_frames"]],
            "collages": [FrameHandle(**c) for c in res["collages"]],
        }

    def decision_ask(question: str, frame: FrameHandle | None = None, text_context: str | None = None) -> bool:
        return bool(
            _rpc(
                "decision_ask",
                question=str(question),
                frame=_serialize_ref(frame) if frame is not None else None,
                text_context=text_context,
            )
        )

    def decision_choose(
        question: str,
        choices: list[str] | dict[str, str],
        frame: FrameHandle | None = None,
        text_context: str | None = None,
    ) -> str | None:
        return _rpc(
            "decision_choose",
            question=str(question),
            choices=choices,
            frame=_serialize_ref(frame) if frame is not None else None,
            text_context=text_context,
        )

    def distill(
        inputs: Any,
        topic: str,
        max_images: int | None = 3,
        *,
        pick_images: bool = False,
    ) -> dict[str, Any]:
        return dict(
            _rpc(
                "distill",
                inputs=_serialize_frames_expand_longshot(inputs),
                topic=str(topic),
                max_images=max_images,
                pick_images=bool(pick_images),
            )
        )

    def emit(data: Any) -> None:
        _rpc("emit", data=_serialize_ref(data))

    def guard(**overrides: Any) -> GuardProxy:
        return GuardProxy(**overrides)

    # Safe `time` proxy module (only exposes safe wait-backed sleep & timestamps)
    safe_time_mod = types.ModuleType("time")
    safe_time_mod.sleep = lambda s: wait(float(s))  # type: ignore[attr-defined]
    safe_time_mod.time = time.time  # type: ignore[attr-defined]
    safe_time_mod.monotonic = time.monotonic  # type: ignore[attr-defined]

    allowed_imports = SAFE_BASE_IMPORTS | (FULL_EXTRA_IMPORTS if allow_pil_numpy else frozenset())

    def _safe_import(name: str, globals_: Any = None, locals_: Any = None, fromlist: Any = (), level: int = 0) -> Any:
        if level != 0:
            raise ImportError("Relative imports are not allowed in sandbox.")
        if name == "time":
            return safe_time_mod
        root = name.split(".")[0]
        if name not in allowed_imports and root not in allowed_imports:
            raise ImportError(f"Module `{name}` is not allowed in Toco script sandbox.")
        return _builtins.__import__(name, globals_, locals_, fromlist, level)

    def _safe_print(*args: Any, **kwargs: Any) -> None:
        sep = kwargs.get("sep", " ")
        end = kwargs.get("end", "\n")
        stdout_buf.write(sep.join(str(a) for a in args) + end)

    def _safe_getattr(obj: Any, name: str, *default: Any) -> Any:
        if not isinstance(name, str) or name.startswith("_") or name in FORBIDDEN_DUNDER_ATTRS:
            raise AttributeError(f"禁止通过 getattr 访问内部属性 `{name}`。")
        return _builtins.getattr(obj, name, *default)

    def _safe_hasattr(obj: Any, name: str) -> bool:
        if not isinstance(name, str) or name.startswith("_") or name in FORBIDDEN_DUNDER_ATTRS:
            return False
        return _builtins.hasattr(obj, name)

    safe_builtins: dict[str, Any] = {
        "__import__": _safe_import,
        "abs": abs, "all": all, "any": any, "bool": bool, "dict": dict,
        "enumerate": enumerate, "filter": filter, "float": float, "frozenset": frozenset,
        "getattr": _safe_getattr, "hasattr": _safe_hasattr,
        "int": int, "isinstance": isinstance, "issubclass": issubclass, "iter": iter,
        "len": len, "list": list, "map": map, "max": max, "min": min, "next": next,
        "pow": pow, "print": _safe_print, "range": range, "repr": repr,
        "reversed": reversed, "round": round, "set": set, "slice": slice,
        "sorted": sorted, "str": str, "sum": sum, "tuple": tuple, "zip": zip,
        "Exception": Exception, "ValueError": ValueError, "TypeError": TypeError,
        "AttributeError": AttributeError,
        "KeyError": KeyError, "IndexError": IndexError, "RuntimeError": RuntimeError,
    }

    # Build shared execution namespace
    import collections, datetime, math, re, statistics

    ns: dict[str, Any] = {
        "__builtins__": safe_builtins,
        # Pre-imported safe stdlib
        "re": re,
        "json": json,
        "math": math,
        "datetime": datetime,
        "statistics": statistics,
        "collections": collections,
        "time": safe_time_mod,
        # Exceptions
        "ActionError": _WorkerActionError,
        # Group 1
        "tap": tap,
        "double_tap": double_tap,
        "long_press": long_press,
        "swipe": swipe,
        "drag": drag,
        "pinch": pinch,
        "type_text": type_text,
        "press_key": press_key,
        "key": press_key,  # quiet alias
        "wait": wait,
        # Group 2
        "see": see,
        "assert_see": assert_see,
        "wait_until": wait_until,
        "escalate": escalate,
        "foreground_app": foreground_app,
        # Group 3
        "snapshot": snapshot,
        "longshot": longshot,
        "longshot_start": longshot_start,
        "longshot_end": longshot_end,
        # Group 4
        "ocr_text": ocr_text,
        "extract_items": extract_items,
        "ItemDeduper": ItemDeduperProxy,
        "decision_filter": decision_filter,
        "decision_pick_images": decision_pick_images,
        "decision_ask": decision_ask,
        "decision_choose": decision_choose,
        "distill": distill,
        "emit": emit,
        "guard": guard,
        "popup_guard": guard,  # quiet compatibility alias
    }

    # Pre-load transparent glass-box macros:
    # 1) Builtin defaults -> `macros.<fn>`
    # 2) Disk `device_macros.py` -> overrides/extends `macros.<fn>`
    # 3) Disk `apps/<slug>/macros.py` -> nested `macros.<slug>.*` & `macros.<alias>.*` (silent global load)
    macros_ns = types.SimpleNamespace()
    ns["macros"] = macros_ns
    macro_exec_env = dict(ns)

    def _exec_and_bind(src: str, target_ns: types.SimpleNamespace, env: dict[str, Any], tag: str) -> None:
        before = {k: id(v) for k, v in env.items()}
        try:
            exec(compile(src, f"<macro:{tag}>", "exec"), env, env)
            for k, v in env.items():
                if not k.startswith("_") and callable(v) and before.get(k) != id(v):
                    setattr(target_ns, k, v)
        except Exception:
            pass

    for m_name, m_src in macro_sources.items():
        _exec_and_bind(m_src, macros_ns, macro_exec_env, m_name)

    if isinstance(macro_bundle, dict):
        for idx, dev_src in enumerate(macro_bundle.get("device_sources") or []):
            if isinstance(dev_src, str) and dev_src.strip():
                _exec_and_bind(dev_src, macros_ns, macro_exec_env, f"device_{idx}")

        for slug, info in (macro_bundle.get("app_namespaces") or {}).items():
            src = info.get("source") if isinstance(info, dict) else None
            if not isinstance(src, str) or not src.strip():
                continue
            app_env = dict(macro_exec_env)
            sub_ns = types.SimpleNamespace()
            _exec_and_bind(src, sub_ns, app_env, f"app:{slug}")
            if getattr(sub_ns, "__dict__", None):
                setattr(macros_ns, slug, sub_ns)
                for alias in info.get("aliases") or []:
                    if isinstance(alias, str) and alias.isidentifier() and not alias.startswith("_"):
                        setattr(macros_ns, alias, sub_ns)

    # Execute user script (with Jupyter-style trailing data-expression capture into `__last_expr__`
    # so scripts ending in e.g. `pages_data` or `{"k": v}` never silently drop results when `result =` is omitted)
    status = "ok"
    reason = ""
    detail = ""
    failed_line: int | None = None
    try:
        parsed_tree = ast.parse(code, filename="<script>")
        if parsed_tree.body and isinstance(parsed_tree.body[-1], ast.Expr):
            last_expr = parsed_tree.body[-1]
            if isinstance(
                last_expr.value,
                (
                    ast.Name,
                    ast.Dict,
                    ast.List,
                    ast.Tuple,
                    ast.Set,
                    ast.Subscript,
                    ast.BinOp,
                    ast.ListComp,
                    ast.DictComp,
                    ast.SetComp,
                    ast.Constant,
                ),
            ):
                assign_node = ast.Assign(
                    targets=[ast.Name(id="__last_expr__", ctx=ast.Store())],
                    value=last_expr.value,
                )
                ast.copy_location(assign_node, last_expr)
                parsed_tree.body[-1] = assign_node
                ast.fix_missing_locations(parsed_tree)
        compiled = compile(parsed_tree, "<script>", "exec")
        exec(compiled, ns, ns)
    except _WorkerHostHalt as h:
        status = h.status
        reason = h.reason
        detail = h.detail
        failed_line = h.line
    except _WorkerActionError as ae:
        status = "escalated"
        reason = "action_error"
        detail = str(ae)
        tb = traceback.extract_tb(ae.__traceback__)
        for fr in reversed(tb):
            if fr.filename == "<script>":
                failed_line = fr.lineno
                break
    except Exception as exc:
        status = "runtime_error"
        reason = type(exc).__name__
        detail = f"{type(exc).__name__}: {exc}"
        tb = traceback.extract_tb(exc.__traceback__)
        for fr in reversed(tb):
            if fr.filename == "<script>":
                failed_line = fr.lineno
                break

    if "result" in ns:
        final_result = _serialize_ref(ns.get("result"))
    elif "__last_expr__" in ns and ns.get("__last_expr__") is not None:
        final_result = _serialize_ref(ns.get("__last_expr__"))
    else:
        final_result = None
    out_text = stdout_buf.getvalue()
    if len(out_text) > MAX_STDOUT_CHARS:
        out_text = out_text[:MAX_STDOUT_CHARS] + "\n...[stdout truncated]"

    try:
        conn.send(
            {
                "op": "__done__",
                "status": status,
                "reason": reason,
                "detail": detail,
                "failed_line": failed_line,
                "result": final_result,
                "stdout": out_text,
            }
        )
    except (BrokenPipeError, EOFError, OSError):
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Trusted Host Orchestrator (sole holder of device, API keys, and budgets)
# ---------------------------------------------------------------------------


@dataclass
class _LongshotBuffer:
    name: str
    media_ids: list[str] = field(default_factory=list)
    active: bool = True
    stitched_media_id: str | None = None


class ScriptOrchestrator:
    """Host-side RPC dispatcher and guardrail enforcer for `run_script`."""

    def __init__(
        self,
        *,
        driver: DeviceDriver,
        gate: DeviceGate,
        decision_client: DecisionClient,
        media: MediaStore,
        recorder: RunRecorder,
        actions: Any | None = None,
        decision_model: str = "gemini-decision-2",
        ocr_runner: OcrRunner | None = None,
        ocr_backend: str | None = None,
        on_action_hook: Callable[[str, str | None, str], dict[str, Any] | None] | None = None,
        macro_loader: Callable[[], dict[str, Any]] | None = None,
    ):
        self.driver = driver
        self.gate = gate
        self.decision_client = decision_client
        self.media = media
        self.recorder = recorder
        self.actions = actions
        self.decision_model = decision_model
        self.ocr_runner = ocr_runner
        self.ocr_backend = ocr_backend
        # Optional hook for L2 StepLedger & supervision lock synchronization
        self.on_action_hook = on_action_hook
        # Optional global disk macro loader (`RoadbookV2Manager.load_all_macros`)
        self.macro_loader = macro_loader
        # Pre-tap 15ms local ROI stability guard (catches mid-flight list/page drift with 0% FPR)
        self.pre_tap_roi_guard: bool = True
        self.pre_tap_check_min_age_s: float = 0.12

    def run_script(
        self,
        code: str,
        *,
        profile: ProfileName = "full",
        summary: str = "",
        max_actions: int | None = None,
        max_decision_calls: int | None = None,
        max_wall_s: float | None = None,
        extra_macros: dict[str, str] | None = None,
        initial_img: Image.Image | None = None,
        initial_media_id: str | None = None,
        initial_img_ts: float | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> dict[str, Any]:
        """Validate and run a restricted Python orchestration script inside an isolated worker."""
        prof = SCRIPT_PROFILES.get(profile, SCRIPT_PROFILES["full"])
        ok_ast, err_ast, cleaned_code = validate_script_ast(code, prof)
        if not ok_ast:
            return {
                "status": "syntax_error",
                "reason": "ast_rejected",
                "detail": err_ast or "invalid_script",
                "failed_at": None,
                "result": None,
                "emitted": [],
                "stdout": "",
                "recent_steps": [],
                "latest_media_id": None,
                "actions_done": 0,
            }

        eff_max_actions = min(300, max(1, int(max_actions))) if max_actions is not None else prof.max_actions
        eff_max_dec = (
            min(300, max(1, int(max_decision_calls)))
            if max_decision_calls is not None
            else prof.max_decision_calls
        )
        eff_max_wall = min(600.0, max(5.0, float(max_wall_s))) if max_wall_s is not None else prof.max_wall_s

        macro_sources = dict(DEFAULT_BUILTIN_MACROS)
        if extra_macros:
            macro_sources.update(extra_macros)

        macro_bundle: dict[str, Any] | None = None
        if self.macro_loader is not None:
            try:
                macro_bundle = self.macro_loader()
            except Exception:
                macro_bundle = None

        src_lines = cleaned_code.splitlines()
        t_start = time.monotonic()
        deadline = t_start + eff_max_wall

        init_fg_pair: tuple[str, str] = ("", "")
        try:
            _fg0 = self.driver.foreground_app() or {}
            init_fg_pair = (str(_fg0.get("package") or ""), str(_fg0.get("activity") or ""))
        except Exception:
            pass

        # Per-run host state (strictly stateless across runs; optionally seeded with fresh previous screenshot)
        state: dict[str, Any] = {
            "actions_done": 0,
            "decision_calls": 0,
            "emitted": [],
            "snapshots": {},
            "recent_steps": [],
            "latest_media_id": initial_media_id,
            "latest_img": initial_img,
            "latest_img_ts": (
                float(initial_img_ts)
                if (initial_img is not None and initial_img_ts is not None)
                else (time.monotonic() if initial_img is not None else 0.0)
            ),
            "frame_captured_in_run": False,
            "last_before_media_id": initial_media_id,
            "last_before_img": initial_img,
            "last_fg_pair": init_fg_pair,
            "page_epoch": 0,
            "frame_epochs": ({str(initial_media_id): 0} if initial_media_id else {}),
            "dedupers": {},
            "longshots": {},
            "active_ls_ids": [],
            "guard_stack": [
                {
                    "popup_ad": "close",
                    "popup_benefit": "escalate",
                    "safety": "escalate",
                    "error_page": "retry",
                    "watch": None,
                }
            ],
            "stagnant_streak": 0,
            "last_action_kind": None,
            "allow_hardcoded_xy": bool(prof.allow_hardcoded_xy),
            "profile_name": prof.name,
        }

        ctx = multiprocessing.get_context("spawn")
        host_conn, worker_conn = ctx.Pipe(duplex=True)
        proc = ctx.Process(
            target=_worker_main,
            args=(worker_conn, cleaned_code, prof.allow_pil_numpy, macro_sources, macro_bundle),
            daemon=True,
        )

        with self.recorder.span(
            kind="tool",
            name="run_script",
            input_data={
                "profile": prof.name,
                "summary": summary[:160],
                "max_actions": eff_max_actions,
                "code_lines": len(src_lines),
            },
        ) as sp:
            with self.gate.acquire(reason="run_script"):
                proc.start()
                worker_conn.close()
                done_msg: dict[str, Any] | None = None
                try:
                    while True:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            proc.terminate()
                            done_msg = {
                                "status": "budget_paused",
                                "reason": "wall_timeout",
                                "detail": f"达到单次剧本时长上限 ({eff_max_wall:.0f}s)，已安全暂停。",
                                "failed_line": None,
                                "result": None,
                                "stdout": "",
                            }
                            break
                        if not host_conn.poll(min(0.25, rem)):
                            if not proc.is_alive():
                                break
                            continue
                        msg = host_conn.recv()
                        op = msg.get("op")
                        if op == "__done__":
                            done_msg = msg
                            break
                        try:
                            resp = self._dispatch_rpc(
                                op=str(op),
                                args=msg.get("args") or {},
                                lineno=msg.get("line"),
                                state=state,
                                eff_max_actions=eff_max_actions,
                                eff_max_dec=eff_max_dec,
                                deadline=deadline,
                                sleep_fn=sleep_fn,
                            )
                        except Exception as exc:
                            resp = {
                                "kind": "halt",
                                "status": "runtime_error",
                                "reason": type(exc).__name__,
                                "detail": f"主机执行 `{op}` 异常 ({type(exc).__name__}): {exc}",
                                "line": msg.get("line"),
                            }
                        host_conn.send(resp)
                finally:
                    try:
                        host_conn.close()
                    except Exception:
                        pass
                    proc.join(timeout=2.0)
                    if proc.is_alive():
                        proc.kill()
                        proc.join(timeout=1.0)

            if done_msg is None:
                done_msg = {
                    "status": "runtime_error",
                    "reason": "worker_crashed",
                    "detail": "沙盒工作进程意外退出。",
                    "failed_line": None,
                    "result": None,
                    "stdout": "",
                }

            # If halted mid-longshot, gracefully stitch already captured frames so nothing is wasted!
            partial_longshot_mid: str | None = None
            for ls_id in list(state["active_ls_ids"]):
                buf: _LongshotBuffer = state["longshots"][ls_id]
                if buf.active and buf.media_ids:
                    try:
                        paths = [self.media.get_path(mid) for mid in buf.media_ids]
                        stitched, _ = stitch_screenshots(paths)
                        partial_longshot_mid, _, _ = self.media.save_image(stitched, tag=f"partial_{buf.name}")
                        buf.stitched_media_id = partial_longshot_mid
                        buf.active = False
                    except Exception:
                        pass

            # Ensure latest screenshot is available on non-ok exits
            if done_msg.get("status") != "ok" and state["latest_media_id"] is None:
                try:
                    im = self._screenshot_retry()
                    mid, _, _ = self.media.save_image(im, tag="script_halt")
                    state["latest_media_id"] = mid
                    state["latest_img"] = im
                    state["latest_img_ts"] = time.monotonic()
                except Exception:
                    pass

            failed_line = done_msg.get("failed_line")
            failed_at = None
            if failed_line is not None and 1 <= int(failed_line) <= len(src_lines):
                failed_at = {"line": int(failed_line), "code": src_lines[int(failed_line) - 1].strip()}
            elif failed_line is not None:
                failed_at = {"line": int(failed_line), "code": ""}

            # Lean context-safe packet (ZERO billing/cost/token leaks into LLM context!)
            duration_ms = round((time.monotonic() - t_start) * 1000.0, 2)
            out_packet: dict[str, Any] = {
                "run_id": sp.run_id,
                "duration_ms": duration_ms,
                "status": done_msg.get("status", "ok"),
                "reason": done_msg.get("reason", ""),
                "detail": done_msg.get("detail", ""),
                "failed_at": failed_at,
                "result": done_msg.get("result"),
                "emitted": state["emitted"],
                "snapshots": state["snapshots"],
                "stdout": done_msg.get("stdout", ""),
                "partial_longshot_media_id": partial_longshot_mid,
                "recent_steps": state["recent_steps"][-8:],
                "latest_media_id": state["latest_media_id"],
                "actions_done": state["actions_done"],
            }

            st_final = str(out_packet["status"])
            sp.status = {
                "ok": "ok",
                "budget_paused": "checkpoint",
                "escalated": "escalate",
            }.get(st_final, "error")
            sp.summary = (
                out_packet["detail"]
                or (f"run_script 完成（{out_packet['actions_done']} 步动作）" if st_final == "ok" else out_packet["reason"])
            )[:240]
            sp.output = {
                "status": st_final,
                "reason": out_packet["reason"],
                "actions_done": out_packet["actions_done"],
                "decision_calls": state["decision_calls"],
                "failed_at": failed_at,
                "recent_steps": out_packet["recent_steps"],
                "emitted_count": len(state["emitted"]),
                "latest_media_id": out_packet["latest_media_id"],
            }
            if out_packet["latest_media_id"]:
                sp.artifacts = {"screenshot_id": str(out_packet["latest_media_id"])}
            return out_packet

    # ---- Host RPC Dispatcher ----

    def _active_guard(self, state: dict[str, Any]) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        for g in state["guard_stack"]:
            merged.update(g)
        # Safety redline can NEVER be turned off
        merged["safety"] = "escalate"
        return merged

    def _build_hitchhike_questions(self, guard_cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
        qs: dict[str, dict[str, Any]] = {}
        if guard_cfg.get("error_page") in ("retry", "escalate"):
            qs["guard_error_page"] = {
                "type": "noul",
                "instructions": "当前页面是否显示网络异常、加载失败、服务器开小差、404 或空白重试错误页？",
            }
        watch_cond = guard_cfg.get("watch")
        if watch_cond and str(watch_cond).strip():
            qs["guard_watch_hit"] = {
                "type": "noul",
                "instructions": f"当前屏幕画面是否已经命中监听条件：{str(watch_cond).strip()}？",
            }
        return qs

    def _screenshot_retry(self, retries: int = 3) -> Image.Image:
        last_exc: Exception | None = None
        for attempt in range(max(1, retries)):
            try:
                return self.driver.screenshot()
            except Exception as exc:
                last_exc = exc
                if attempt + 1 < retries:
                    time.sleep(0.25)
        assert last_exc is not None
        raise last_exc

    def _record_frame(self, state: dict[str, Any], img: Image.Image, mid: str, *, bump_epoch: bool = False) -> None:
        if bump_epoch:
            state["page_epoch"] = int(state.get("page_epoch", 0)) + 1
        state["latest_img"] = img
        state["latest_media_id"] = mid
        state["latest_img_ts"] = time.monotonic()
        state["frame_captured_in_run"] = True
        state["frame_epochs"][mid] = int(state.get("page_epoch", 0))

    def _register_snapshot(
        self,
        state: dict[str, Any],
        base_tag: str,
        media_id: str,
        path: str | Path | None = None,
    ) -> str:
        """Register a media_id into `state['snapshots']` without clobbering earlier distinct tags."""
        tag = str(base_tag or "snap").strip() or "snap"
        if tag in state["snapshots"] and state["snapshots"][tag].get("media_id") != str(media_id):
            idx = 2
            while f"{tag}_{idx}" in state["snapshots"]:
                idx += 1
            tag = f"{tag}_{idx}"
        if path is None:
            try:
                path = self.media.get_path(str(media_id))
            except Exception:
                path = ""
        state["snapshots"][tag] = {"media_id": str(media_id), "path": str(path or "")}
        return tag

    def _find_snapshot_tag_by_media_id(self, state: dict[str, Any], media_id: str) -> str | None:
        mid_s = str(media_id)
        for k, v in state["snapshots"].items():
            if isinstance(v, dict) and str(v.get("media_id") or "") == mid_s:
                return str(k)
        return None

    def _capture(self, state: dict[str, Any], tag: str = "step", *, allow_reuse_s: float = 0.0) -> tuple[Image.Image, str]:
        if (
            allow_reuse_s > 0.0
            and state["latest_img"] is not None
            and state["latest_media_id"] is not None
            and (time.monotonic() - float(state.get("latest_img_ts", 0.0))) <= allow_reuse_s
        ):
            return state["latest_img"], str(state["latest_media_id"])
        img = self._screenshot_retry()
        mid, _, _ = self.media.save_image(img, tag=tag)
        self._record_frame(state, img, mid, bump_epoch=False)
        return img, mid

    @staticmethod
    def _is_black_secure_screen(img: Image.Image) -> bool:
        """Fast 0-token detector for Android FLAG_SECURE pure-black frames (passwords/payments)."""
        w, h = img.size
        if w < 40 or h < 40:
            return False
        crop = img.convert("RGB").crop(
            (int(w * 0.15), int(h * 0.15), max(int(w * 0.15) + 1, int(w * 0.85)), max(int(h * 0.15) + 1, int(h * 0.85)))
        )
        extrema = crop.getextrema()
        return all(hi <= 4 for (_lo, hi) in extrema)

    def _consume_action(
        self,
        state: dict[str, Any],
        label: str,
        eff_max_actions: int,
        lineno: int | None,
    ) -> dict[str, Any] | None:
        if state["actions_done"] >= eff_max_actions:
            return {
                "kind": "halt",
                "status": "budget_paused",
                "reason": "action_budget_reached",
                "detail": f"已执行 {state['actions_done']} 步动作达到本次预算上限 ({eff_max_actions})，请看当前画面决定下一步。",
                "line": lineno,
            }
        state["actions_done"] += 1
        state["recent_steps"].append(f"#{state['actions_done']} {label}")
        return None

    def _flag_secure_halt(self, img: Image.Image | None, lineno: int | None) -> dict[str, Any] | None:
        """Return an immediate escalated halt if `img` is a FLAG_SECURE pure-black frame (0-Token)."""
        if img is None or not self._is_black_secure_screen(img):
            return None
        fg_info = ""
        try:
            fg = self.driver.foreground_app() or {}
            if fg.get("package") or fg.get("activity"):
                fg_info = f"（当前前台：{fg.get('package')}/{fg.get('activity')}）"
        except Exception:
            pass
        return {
            "kind": "halt",
            "status": "escalated",
            "reason": "flag_secure_screen",
            "detail": f"检测到受系统保护的纯黑画面（FLAG_SECURE，常见于密码/支付/隐私页）{fg_info}，已立即刹车交权。",
            "line": lineno,
        }

    def _after_action_hook(
        self,
        state: dict[str, Any],
        action_name: str,
        label: str,
        lineno: int | None,
        *,
        point_norm: list[float] | None = None,
        start_norm: list[float] | None = None,
        end_norm: list[float] | None = None,
    ) -> dict[str, Any] | None:
        if self.on_action_hook is None:
            return None
        try:
            sig = inspect.signature(self.on_action_hook)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            accepts_before = "before_media_id" in sig.parameters or has_varkw
            accepts_coords = "point_norm" in sig.parameters or has_varkw
        except Exception:
            accepts_before = False
            accepts_coords = False
        if accepts_before or accepts_coords:
            kw: dict[str, Any] = {}
            if accepts_before:
                kw["before_media_id"] = state.get("last_before_media_id")
                kw["before_img"] = state.get("last_before_img")
            if accepts_coords:
                kw["point_norm"] = point_norm
                kw["start_norm"] = start_norm
                kw["end_norm"] = end_norm
            hook_res = self.on_action_hook(action_name, state["latest_media_id"], label, **kw)
        else:
            hook_res = self.on_action_hook(action_name, state["latest_media_id"], label)
        if hook_res and hook_res.get("locked"):
            hk_kind = str(hook_res.get("kind") or "checkpoint").lower()
            halt_status = "escalated" if hk_kind == "escalate" else "budget_paused"
            return {
                "kind": "halt",
                "status": halt_status,
                "reason": str(hook_res.get("reason") or "supervision_checkpoint"),
                "detail": str(hook_res.get("detail") or "已触达上级巡检检查点，请汇报当前进展。"),
                "line": lineno,
            }
        return None

    def _invalidate_actions_cache(self) -> None:
        if self.actions is not None:
            try:
                self.actions._invalidate_frame_cache()
            except Exception:
                pass

    def _consume_decision(self, state: dict[str, Any], eff_max_dec: int, lineno: int | None) -> dict[str, Any] | None:
        if state["decision_calls"] >= eff_max_dec:
            return {
                "kind": "halt",
                "status": "budget_paused",
                "reason": "decision_budget_reached",
                "detail": f"决策模型调用已达本次上限 ({eff_max_dec})，请检查当前画面。",
                "line": lineno,
            }
        state["decision_calls"] += 1
        return None

    def _extract_ocr_runner(self) -> OcrRunner:
        if self.ocr_runner is not None:
            return self.ocr_runner
        backend = self.ocr_backend
        return lambda ps: run_ocr(ps, purpose="extract", backend=backend)

    def _activity_risk_guard(
        self,
        state: dict[str, Any],
        img: Image.Image | None,
        lineno: int | None,
        eff_max_dec: int,
    ) -> dict[str, Any] | None:
        """0-Token foreground Activity monitor: only invokes Decision guard when transitioning into a risk Activity."""
        guard_cfg = self._active_guard(state)
        if guard_cfg.get("safety") == "ignore":
            return None
        try:
            fg = self.driver.foreground_app() or {}
        except Exception:
            return None
        pkg = str(fg.get("package") or "")
        act = str(fg.get("activity") or "")
        cur_pair = (pkg, act)
        prev_pair = state.get("last_fg_pair")
        state["last_fg_pair"] = cur_pair
        if not act or cur_pair == prev_pair:
            return None
        if not _RISK_ACTIVITY_RE.search(act):
            return None
        # Confirmed Activity transition into login/auth/captcha/pay/checkout screen -> verify via lightweight Decision ask
        if img is not None:
            dec_halt = self._consume_decision(state, eff_max_dec, lineno)
            if dec_halt:
                return dec_halt
            yes, _, ask_meta = decision_ask(
                self.decision_client,
                "当前页面是否为需要人工介入的账号登录、短信验证码、人机验证(CAPTCHA)或订单结算/立即支付确认界面？",
                frame=img,
                model=self.decision_model,
                check_popup=True,
                recorder=self.recorder,
            )
            popup_info = (ask_meta or {}).get("popup") or {}
            is_risk = bool(yes or (popup_info.get("present") and popup_info.get("kind") == "auth_or_risk"))
            if not is_risk:
                return None
        return {
            "kind": "halt",
            "status": "escalated",
            "reason": "safety_redline_activity",
            "detail": f"安全红线守卫检测到前台跃迁至敏感风控页面（{pkg}/{act}），已自动刹车交权。",
            "line": lineno,
        }

    def _resolve_ocr_exact(self, img: Image.Image, exact_text: str) -> tuple[str, list[float] | None]:
        """Run unified local OCR exact match (shared with `OcrLocatorBackend`) with safe icon-prefix stripping."""
        status, pt_norm, _blk, _mode = locate_ocr_exact_on_image(
            img,
            exact_text,
            ocr_backend=self.ocr_backend,
            ocr_runner=self.ocr_runner,
        )
        return status, pt_norm

    def _try_dismiss_ad(self, state: dict[str, Any], img: Image.Image, deadline: float, sleep_fn: Callable[[float], None]) -> bool:
        """Auto-dismiss ad/noise popup by locating its close (X/跳过/关闭) button."""
        state["decision_calls"] = int(state.get("decision_calls", 0)) + 1
        loc = locate_direct_coord(
            self.decision_client,
            img,
            "关闭当前广告弹窗的按钮（右上角叉号 X、跳过、关闭、暂不、以后再说）",
            check_popup=False,
            model=self.decision_model,
            recorder=self.recorder,
        )
        self._invalidate_actions_cache()
        if loc.get("route") == "TAP_DIRECT" and loc.get("point_px"):
            px, py = loc["point_px"]
            self.driver.tap(px, py)
            wait_and_settle("navigate", screenshot_fn=self._screenshot_retry, sleep_fn=sleep_fn, deadline_mono=deadline)
            return True
        self.driver.press_key("back")
        wait_and_settle("navigate", screenshot_fn=self._screenshot_retry, sleep_fn=sleep_fn, deadline_mono=deadline)
        return True

    def _resolve_target_point(
        self,
        *,
        exact_text: str | None,
        intent: str | None,
        xy: list[float] | None,
        require: str | None,
        state: dict[str, Any],
        eff_max_dec: int,
        lineno: int | None,
        deadline: float,
        sleep_fn: Callable[[float], None],
    ) -> tuple[tuple[int, int] | None, dict[str, Any] | None]:
        """Resolve normalized/OCR/Decision-2 target point with free-hitchhike guard enforcement."""
        img = state["latest_img"]
        # For dynamic OCR/Decision targeting, ALWAYS refresh stale (>0.8s) frames even within the same run!
        is_dynamic = bool(exact_text or intent or require)
        frame_age_s = time.monotonic() - float(state.get("latest_img_ts", 0.0))
        if img is None or (is_dynamic and frame_age_s > 0.8):
            img, _ = self._capture(state, tag="pre_loc")
        state["last_loc_ref_img"] = img
        state["last_loc_ref_ts"] = float(state.get("latest_img_ts", time.monotonic()))
        w, h = img.size

        # 1. Explicit xy (allowed for L3 current page or runtime item.xy) when no `require` guard needed
        if xy is not None and not require:
            nx, ny = float(xy[0]), float(xy[1])
            px = max(0, min(w - 1, int(round(nx / 1000.0 * w))))
            py = max(0, min(h - 1, int(round(ny / 1000.0 * h))))
            return (px, py), None

        # 2. Fast local Mac OCR exact text when no `require` guard requested
        if exact_text and not require:
            status_ocr, pt_norm = self._resolve_ocr_exact(img, exact_text)
            if status_ocr == "unique" and pt_norm is not None:
                px = max(0, min(w - 1, int(round(pt_norm[0] / 1000.0 * w))))
                py = max(0, min(h - 1, int(round(pt_norm[1] / 1000.0 * h))))
                return (px, py), None
            if not intent:
                return None, {
                    "kind": "action_error",
                    "reason": f"ocr_{status_ocr}",
                    "detail": f"OCR 查找「{exact_text}」结果为 {status_ocr}，且未提供 intent 视觉回退描述。",
                }

        # 3. Decision-2 1-shot direct_coord + free-hitchhike guards (with up to 2 ad-dismiss retries)
        eff_intent = (intent or "").strip() or (f"文字为「{exact_text}」的可点击控件" if exact_text else "")
        if not eff_intent and xy is None:
            return None, {"kind": "action_error", "reason": "missing_target", "detail": "未提供 exact_text、intent 或 xy。"}

        guard_cfg = self._active_guard(state)
        extra_qs = self._build_hitchhike_questions(guard_cfg)

        for attempt in range(3):
            dec_halt = self._consume_decision(state, eff_max_dec, lineno)
            if dec_halt:
                return None, dec_halt
            loc = locate_direct_coord(
                self.decision_client,
                img,
                eff_intent or "目标位置",
                precondition=require,
                check_popup=True,
                extra_questions=extra_qs or None,
                model=self.decision_model,
                recorder=self.recorder,
            )
            route = loc.get("route")
            ex_ans = loc.get("extra_answers") or {}

            # Check custom watch hitchhike guard
            if "guard_watch_hit" in ex_ans and (ex_ans["guard_watch_hit"].get("score") or 0.0) >= 0.70:
                return None, {
                    "kind": "halt",
                    "status": "escalated",
                    "reason": "guard_watch_hit",
                    "detail": f"搭便车监听守卫命中：{guard_cfg.get('watch')}",
                    "line": lineno,
                }

            # Check error page hitchhike guard
            if "guard_error_page" in ex_ans and (ex_ans["guard_error_page"].get("score") or 0.0) >= 0.72:
                if guard_cfg.get("error_page") == "retry" and attempt == 0:
                    wait_and_settle("load", screenshot_fn=self._screenshot_retry, sleep_fn=sleep_fn, deadline_mono=deadline)
                    img, _ = self._capture(state, tag="err_retry")
                    continue
                return None, {
                    "kind": "halt",
                    "status": "escalated",
                    "reason": "error_page_detected",
                    "detail": "搭便车异常页守卫检测到断网/加载失败页面。",
                    "line": lineno,
                }

            if route == "POPUP_RISK":
                return None, {
                    "kind": "halt",
                    "status": "escalated",
                    "reason": "safety_redline_popup",
                    "detail": "安全红线守卫拦截到登录/验证码/人机验证/支付或高风险弹窗，必须交还人工或 L3 处理。",
                    "line": lineno,
                }
            def _relocate_ignoring_popup() -> tuple[tuple[int, int] | None, dict[str, Any] | None]:
                ign_halt = self._consume_decision(state, eff_max_dec, lineno)
                if ign_halt:
                    return None, ign_halt
                loc_ign = locate_direct_coord(
                    self.decision_client,
                    img,
                    eff_intent or "目标位置",
                    precondition=require,
                    check_popup=False,
                    model=self.decision_model,
                    recorder=self.recorder,
                )
                extra_calls = max(0, int(loc_ign.get("api_calls", 1)) - 1)
                if extra_calls:
                    state["decision_calls"] = int(state.get("decision_calls", 0)) + extra_calls
                ign_route = str(loc_ign.get("route") or "")
                if ign_route == "PRECONDITION_FAILED":
                    return None, {
                        "kind": "halt",
                        "status": "escalated",
                        "reason": "require_failed",
                        "detail": f"前置硬校验 require 未通过：{require}（score={loc_ign.get('precondition_score')}）",
                        "line": lineno,
                    }
                if ign_route == "TAP_DIRECT":
                    if xy is not None:
                        px = max(0, min(w - 1, int(round(float(xy[0]) / 1000.0 * w))))
                        py = max(0, min(h - 1, int(round(float(xy[1]) / 1000.0 * h))))
                        return (px, py), None
                    if loc_ign.get("point_px"):
                        pt_px = loc_ign["point_px"]
                        return (int(pt_px[0]), int(pt_px[1])), None
                return None, {
                    "kind": "action_error",
                    "reason": ign_route or "target_not_found",
                    "detail": f"忽略弹窗后仍未定位到「{eff_intent}」。",
                }

            if route == "POPUP_BENEFIT":
                pol_ben = guard_cfg.get("popup_benefit")
                if pol_ben == "ignore":
                    return _relocate_ignoring_popup()
                if pol_ben == "close" and attempt < 2:
                    self._try_dismiss_ad(state, img, deadline, sleep_fn)
                    img, _ = self._capture(state, tag="after_benefit_close")
                    continue
                return None, {
                    "kind": "halt",
                    "status": "escalated",
                    "reason": "valuable_benefit_popup",
                    "detail": "弹窗守卫检测到高价值福利/领券弹窗，已暂停交权。",
                    "line": lineno,
                }
            if route == "POPUP_AD":
                pol_ad = guard_cfg.get("popup_ad")
                if pol_ad == "ignore":
                    return _relocate_ignoring_popup()
                if pol_ad == "close" and attempt < 2:
                    self._try_dismiss_ad(state, img, deadline, sleep_fn)
                    img, _ = self._capture(state, tag="after_ad_close")
                    continue
                return None, {
                    "kind": "halt",
                    "status": "escalated",
                    "reason": "ad_popup",
                    "detail": "检测到广告弹窗且未能自动关闭。",
                    "line": lineno,
                }
            if route == "PRECONDITION_FAILED":
                return None, {
                    "kind": "halt",
                    "status": "escalated",
                    "reason": "require_failed",
                    "detail": f"前置硬校验 require 未通过：{require}（score={loc.get('precondition_score')}）",
                    "line": lineno,
                }
            if route == "NOT_ON_PAGE":
                r_info = loc.get("refine_info") or {}
                if r_info.get("rejected_by_refine"):
                    detail_msg = (
                        f"页面未找到目标控件「{eff_intent}」"
                        f"（粗定位 exist={loc.get('exist_score')}，但局部精修复核 r_exist={r_info.get('r_exist')} 未通过）"
                    )
                else:
                    detail_msg = f"页面未找到目标控件「{eff_intent}」（exist={loc.get('exist_score')}）"
                return None, {
                    "kind": "action_error",
                    "reason": "target_not_found",
                    "detail": detail_msg,
                }
            if route == "TAP_DIRECT":
                if xy is not None:
                    px = max(0, min(w - 1, int(round(float(xy[0]) / 1000.0 * w))))
                    py = max(0, min(h - 1, int(round(float(xy[1]) / 1000.0 * h))))
                    return (px, py), None
                pt_px = loc.get("point_px")
                if pt_px:
                    return (int(pt_px[0]), int(pt_px[1])), None
            return None, {"kind": "action_error", "reason": str(route or "locate_failed"), "detail": "定位失败。"}

        return None, {"kind": "halt", "status": "escalated", "reason": "popup_retry_exhausted", "detail": "连续关闭弹窗重试未果。", "line": lineno}

    def _hydrate_arg(self, obj: Any) -> Any:
        if isinstance(obj, dict) and "__frame__" in obj and len(obj) == 1:
            return self.media.load_image(str(obj["__frame__"]))
        if isinstance(obj, list):
            return [self._hydrate_arg(x) for x in obj]
        return obj

    def _hydrate_strict_frame(self, obj: Any, *, param_name: str = "frame") -> Image.Image:
        if isinstance(obj, dict) and "__frame__" in obj and len(obj) == 1:
            return self.media.load_image(str(obj["__frame__"]))
        raise ValueError(
            f"参数 `{param_name}` 必须是由 snapshot() / longshot 返回的 Frame 对象（收到了 {type(obj).__name__}: {str(obj)[:40]!r}）。"
        )

    def _hydrate_strict_frames(self, obj: Any, *, param_name: str = "images") -> list[Image.Image]:
        seq = obj if isinstance(obj, list) else [obj]
        return [self._hydrate_strict_frame(x, param_name=param_name) for x in seq]

    def _dispatch_rpc(
        self,
        *,
        op: str,
        args: dict[str, Any],
        lineno: int | None,
        state: dict[str, Any],
        eff_max_actions: int,
        eff_max_dec: int,
        deadline: float,
        sleep_fn: Callable[[float], None],
    ) -> dict[str, Any]:
        # ---- Utility / non-action RPCs ----
        if op == "frame_bytes":
            im = self.media.load_image(str(args["media_id"]))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="PNG")
            return {"kind": "ok", "value": buf.getvalue()}

        if op == "guard_push":
            tok = f"g_{len(state['guard_stack'])}"
            state["guard_stack"].append(dict(args.get("overrides") or {}))
            return {"kind": "ok", "value": tok}

        if op == "guard_pop":
            if len(state["guard_stack"]) > 1:
                state["guard_stack"].pop()
            return {"kind": "ok", "value": True}

        if op == "emit":
            state["emitted"].append(args.get("data"))
            return {"kind": "ok", "value": True}

        if op == "escalate":
            return {
                "kind": "halt",
                "status": "escalated",
                "reason": "script_escalated",
                "detail": str(args.get("reason") or "script_escalated"),
                "line": lineno,
            }

        if op == "foreground_app":
            try:
                fg = self.driver.foreground_app() or {}
            except Exception:
                fg = {}
            return {
                "kind": "ok",
                "value": {
                    "package": str(fg.get("package") or ""),
                    "activity": str(fg.get("activity") or ""),
                },
            }

        if op == "deduper_new":
            did = f"dedup_{len(state['dedupers']) + 1}"
            state["dedupers"][did] = ItemDeduper(y_tol_px=float(args.get("y_tol_px", 135.0)))
            return {"kind": "ok", "value": did}

        # ---- Camera & Longshot ----
        if op == "snapshot":
            tag = str(args.get("tag") or "snap")
            img, mid = self._capture(state, tag=tag)
            try:
                spath = str(self.media.get_path(mid))
            except Exception:
                spath = ""
            state["snapshots"][tag] = {"media_id": mid, "path": spath}
            sec_halt = self._flag_secure_halt(img, lineno)
            if sec_halt:
                return sec_halt
            act_halt = self._activity_risk_guard(state, img, lineno, eff_max_dec)
            if act_halt:
                return act_halt
            return {"kind": "ok", "value": {"media_id": mid, "width": img.size[0], "height": img.size[1], "tag": tag}}

        if op == "longshot_start":
            name = str(args.get("name") or "long")
            ls_id = f"ls_{len(state['longshots']) + 1}"
            img, mid = self._capture(state, tag=f"{name}_0")
            buf = _LongshotBuffer(name=name, media_ids=[mid], active=True)
            state["longshots"][ls_id] = buf
            state["active_ls_ids"].append(ls_id)
            sec_halt = self._flag_secure_halt(img, lineno)
            if sec_halt:
                return sec_halt
            return {"kind": "ok", "value": {"ls_id": ls_id}}

        if op in ("longshot_peek", "longshot_end"):
            ls_id = str(args["ls_id"])
            buf = state["longshots"][ls_id]
            paths = [self.media.get_path(mid) for mid in buf.media_ids]
            stitched, _ = stitch_screenshots(paths)
            s_mid, s_path, _ = self.media.save_image(stitched, tag=f"longshot_{buf.name}")
            if op == "longshot_end":
                buf.active = False
                buf.stitched_media_id = s_mid
                if ls_id in state["active_ls_ids"]:
                    state["active_ls_ids"].remove(ls_id)
                state["snapshots"][f"longshot_{buf.name}"] = {"media_id": s_mid, "path": str(s_path)}
            frames_meta = []
            for fmid in buf.media_ids:
                fim = self.media.load_image(fmid)
                frames_meta.append({"media_id": fmid, "width": fim.size[0], "height": fim.size[1], "tag": buf.name})
            return {
                "kind": "ok",
                "value": {
                    "image": {"media_id": s_mid, "width": stitched.size[0], "height": stitched.size[1], "tag": f"longshot_{buf.name}"},
                    "frames": frames_meta,
                },
            }

        # ---- Group 1: Device Gestures ----
        if op in ("tap", "double_tap", "long_press"):
            eff_count = 2 if op == "double_tap" else max(1, min(20, int(args.get("count", 1))))
            eff_interval = max(20, min(500, int(args.get("interval_ms", 80))))
            cnt_suffix = f", count={eff_count}" if op == "tap" and eff_count > 1 else ""
            halt = self._consume_action(
                state,
                f"{op}({args.get('exact_text') or args.get('intent') or args.get('xy')}{cnt_suffix})",
                eff_max_actions,
                lineno,
            )
            if halt:
                return halt
            xy_src_mid = args.get("xy_source_media_id")
            if args.get("xy") is not None and not state.get("allow_hardcoded_xy", True) and not xy_src_mid:
                return {
                    "kind": "halt",
                    "status": "runtime_error",
                    "reason": "L2_COORD_FORBIDDEN",
                    "detail": f"L2 operator 模式禁止向 `{op}` 传入手动坐标 xy（含变量间接传参），请改用 exact_text / intent 或 extract_items 返回的 item.xy。",
                    "line": lineno,
                }
            if xy_src_mid and args.get("xy") is not None:
                src_ep = state["frame_epochs"].get(str(xy_src_mid))
                if src_ep is not None and src_ep != int(state.get("page_epoch", 0)):
                    return {
                        "kind": "action_error",
                        "reason": "stale_item_xy",
                        "detail": (
                            f"拒绝点击过期的 item.xy（来自更早一屏 {xy_src_mid}，屏幕之后已发生滚动或跳转）。"
                            "请先返回对应页或重新调用 extract_items() 获取当前屏坐标。"
                        ),
                    }
            is_dynamic_target = bool(args.get("exact_text") or args.get("intent") or args.get("require"))
            pt, err = self._resolve_target_point(
                exact_text=args.get("exact_text"),
                intent=args.get("intent"),
                xy=args.get("xy"),
                require=args.get("require"),
                state=state,
                eff_max_dec=eff_max_dec,
                lineno=lineno,
                deadline=deadline,
                sleep_fn=sleep_fn,
            )
            if err is not None:
                return err
            assert pt is not None
            # Pre-tap 15ms local ROI stability sentinel: check if the local patch around the resolved
            # target drifted while OCR / Decision / LLM was running; re-locate once for dynamic targets
            # or safely halt for hardcoded xy coordinates.
            ref_img = state.get("last_loc_ref_img") or state["latest_img"]
            ref_ts = float(state.get("last_loc_ref_ts", 0.0) or 0.0)
            if (
                self.pre_tap_roi_guard
                and ref_img is not None
                and (time.monotonic() - ref_ts) >= self.pre_tap_check_min_age_s
            ):
                rw, rh = max(1, ref_img.size[0]), max(1, ref_img.size[1])
                cand_norm = [pt[0] / rw * 1000.0, pt[1] / rh * 1000.0]
                live_img = self._screenshot_retry()
                roi = compute_local_roi_drift(ref_img, live_img, cand_norm)
                if roi["drifted"]:
                    if is_dynamic_target:
                        settled_img, _ = wait_and_settle(
                            "settle_short",
                            screenshot_fn=self._screenshot_retry,
                            sleep_fn=sleep_fn,
                            deadline_mono=deadline,
                        )
                        fresh_im = settled_img or live_img
                        f_mid, _, _ = self.media.save_image(fresh_im, tag="pre_tap_reloc")
                        self._record_frame(state, fresh_im, f_mid, bump_epoch=False)
                        pt, err = self._resolve_target_point(
                            exact_text=args.get("exact_text"),
                            intent=args.get("intent"),
                            xy=args.get("xy"),
                            require=args.get("require"),
                            state=state,
                            eff_max_dec=eff_max_dec,
                            lineno=lineno,
                            deadline=deadline,
                            sleep_fn=sleep_fn,
                        )
                        if err is not None:
                            return err
                        assert pt is not None
                    else:
                        f_mid, _, _ = self.media.save_image(live_img, tag="pre_tap_drift")
                        self._record_frame(state, live_img, f_mid, bump_epoch=True)
                        return {
                            "kind": "action_error",
                            "reason": "target_drifted_before_tap",
                            "detail": (
                                f"点击前局部 ROI 哨兵检测到落点 {args.get('xy')} 区域画面已发生变化"
                                f"（NCC={roi['ncc']:.2f}, 变化像素={roi['p25_jit']*100:.1f}%, ΔL={roi['mean_delta']:.1f}），"
                                "已拦截盲点并返回最新画面，请确认最新界面或改用 exact_text / intent 动态定位。"
                            ),
                        }
            before_img = state["latest_img"]
            state["last_before_img"] = before_img
            state["last_before_media_id"] = state["latest_media_id"]
            px, py = pt
            pt_norm: list[float] | None = None
            if before_img is not None:
                bw, bh = max(1, before_img.size[0]), max(1, before_img.size[1])
                pt_norm = [round(px / bw * 1000.0, 1), round(py / bh * 1000.0, 1)]
            self._invalidate_actions_cache()
            if op == "tap":
                if eff_count == 1:
                    self.driver.tap(px, py)
                elif eff_count == 2:
                    self.driver.double_tap(px, py, interval_ms=eff_interval)
                else:
                    for i in range(eff_count):
                        self.driver.tap(px, py)
                        if i + 1 < eff_count:
                            sleep_fn(eff_interval / 1000.0)
            elif op == "double_tap":
                self.driver.double_tap(px, py, interval_ms=eff_interval)
            else:
                self.driver.long_press(px, py, duration_ms=int(args.get("duration_ms", 800)))
            after_img, _ = wait_and_settle(
                args.get("wait", "navigate"),
                screenshot_fn=self._screenshot_retry,
                sleep_fn=sleep_fn,
                deadline_mono=deadline,
            )
            if after_img is not None:
                mid, _, _ = self.media.save_image(after_img, tag=f"after_{op}")
                changed_now = True
                if before_img is not None:
                    chg = compute_masked_change(before_img, after_img)
                    changed_now = bool(chg["changed"])
                    state["stagnant_streak"] = 0 if changed_now else (state["stagnant_streak"] + 1)
                self._record_frame(state, after_img, mid, bump_epoch=changed_now)
                sec_halt = self._flag_secure_halt(after_img, lineno)
                if sec_halt:
                    return sec_halt
                act_halt = self._activity_risk_guard(state, after_img, lineno, eff_max_dec)
                if act_halt:
                    return act_halt
                if state["stagnant_streak"] >= 3:
                    return {
                        "kind": "halt",
                        "status": "escalated",
                        "reason": "watchdog_stagnant",
                        "detail": "连续 3 次点击操作后屏幕画面完全无变化，看门狗已自动刹车。",
                        "line": lineno,
                    }
            hook_halt = self._after_action_hook(state, op, state["recent_steps"][-1], lineno, point_norm=pt_norm)
            if hook_halt:
                return hook_halt
            return {"kind": "ok", "value": True}

        if op == "swipe":
            raw_dir = args.get("direction")
            start_n = args.get("start")
            end_n = args.get("end")
            if raw_dir:
                direction = str(raw_dir).strip().lower()
            elif start_n is not None and end_n is not None:
                dx_n = float(end_n[0]) - float(start_n[0])
                dy_n = float(end_n[1]) - float(start_n[1])
                if abs(dx_n) >= abs(dy_n):
                    direction = "right" if dx_n >= 0 else "left"
                else:
                    direction = "down" if dy_n >= 0 else "up"
            else:
                direction = "up"
            speed = str(args.get("speed") or "normal").strip().lower()
            halt = self._consume_action(state, f"swipe({direction}, {speed})", eff_max_actions, lineno)
            if halt:
                return halt
            before_img = state["latest_img"]
            if before_img is None:
                before_img, _ = self._capture(state, tag="pre_swipe")
            state["last_before_img"] = before_img
            state["last_before_media_id"] = state["latest_media_id"]
            w, h = before_img.size

            if (start_n is not None or end_n is not None) and not state.get("allow_hardcoded_xy", True):
                return {
                    "kind": "halt",
                    "status": "runtime_error",
                    "reason": "L2_COORD_FORBIDDEN",
                    "detail": "L2 operator 模式禁止向 `swipe` 传入手动数字坐标 `start`/`end`，请使用 `direction` 方向参数。",
                    "line": lineno,
                }
            if start_n is not None and end_n is not None:
                x1, y1 = int(round(float(start_n[0]) / 1000.0 * w)), int(round(float(start_n[1]) / 1000.0 * h))
                x2, y2 = int(round(float(end_n[0]) / 1000.0 * w)), int(round(float(end_n[1]) / 1000.0 * h))
                dur = 900 if speed == "slow_stitch" else (160 if speed == "fast" else 380)
            else:
                if speed == "slow_stitch":
                    # Calibrated zero-inertia 40%-overlap long-screenshot swipe
                    coords = {
                        "up": (0.50, 0.77, 0.50, 0.35),
                        "down": (0.50, 0.35, 0.50, 0.77),
                        "left": (0.80, 0.50, 0.20, 0.50),
                        "right": (0.20, 0.50, 0.80, 0.50),
                    }.get(direction, (0.50, 0.77, 0.50, 0.35))
                    dur = 900
                elif speed == "fast":
                    coords = {
                        "up": (0.50, 0.82, 0.50, 0.22),
                        "down": (0.50, 0.22, 0.50, 0.82),
                        "left": (0.86, 0.50, 0.14, 0.50),
                        "right": (0.14, 0.50, 0.86, 0.50),
                    }.get(direction, (0.50, 0.82, 0.50, 0.22))
                    dur = 160
                else:
                    coords = {
                        "up": (0.50, 0.78, 0.50, 0.26),
                        "down": (0.50, 0.28, 0.50, 0.80),
                        "left": (0.84, 0.50, 0.16, 0.50),
                        "right": (0.16, 0.50, 0.84, 0.50),
                    }.get(direction, (0.50, 0.78, 0.50, 0.26))
                    dur = 380
                x1, y1 = int(round(coords[0] * w)), int(round(coords[1] * h))
                x2, y2 = int(round(coords[2] * w)), int(round(coords[3] * h))

            self._invalidate_actions_cache()
            self.driver.swipe(x1, y1, x2, y2, duration_ms=dur)
            after_img, _ = wait_and_settle(
                args.get("wait", "instant"),
                screenshot_fn=self._screenshot_retry,
                sleep_fn=sleep_fn,
                deadline_mono=deadline,
            )
            assert after_img is not None
            mid, _, _ = self.media.save_image(after_img, tag="after_swipe")
            chg = compute_swipe_change(before_img, after_img)
            self._record_frame(state, after_img, mid, bump_epoch=bool(chg["changed"]))
            state["stagnant_streak"] = 0  # swipes explicitly report `.changed` for scroll-bottom detection
            sec_halt = self._flag_secure_halt(after_img, lineno)
            if sec_halt:
                return sec_halt
            act_halt = self._activity_risk_guard(state, after_img, lineno, eff_max_dec)
            if act_halt:
                return act_halt

            # Automatically append post-swipe frame to any active longshot buffer!
            if chg["changed"]:
                for ls_id in state["active_ls_ids"]:
                    buf = state["longshots"][ls_id]
                    if buf.active:
                        buf.media_ids.append(mid)

            s_norm = [round(x1 / max(1, w) * 1000.0, 1), round(y1 / max(1, h) * 1000.0, 1)]
            e_norm = [round(x2 / max(1, w) * 1000.0, 1), round(y2 / max(1, h) * 1000.0, 1)]
            hook_halt = self._after_action_hook(
                state,
                "swipe",
                state["recent_steps"][-1],
                lineno,
                start_norm=s_norm,
                end_norm=e_norm,
            )
            if hook_halt:
                return hook_halt
            return {
                "kind": "ok",
                "value": {
                    "changed": bool(chg["changed"]),
                    "changed_ratio": float(chg["changed_ratio"]),
                    "media_id": mid,
                },
            }

        if op == "drag":
            halt = self._consume_action(state, "drag(...)", eff_max_actions, lineno)
            if halt:
                return halt
            img = state["latest_img"] or self._capture(state, tag="pre_drag")[0]
            w, h = img.size

            def _resolve_endpt(val: Any) -> tuple[tuple[int, int] | None, dict[str, Any] | None]:
                if isinstance(val, (list, tuple)) and len(val) == 2:
                    if not state.get("allow_hardcoded_xy", True):
                        return None, {
                            "kind": "halt",
                            "status": "runtime_error",
                            "reason": "L2_COORD_FORBIDDEN",
                            "detail": "L2 operator 模式禁止向 `drag` 传入手动数字坐标。",
                            "line": lineno,
                        }
                    return (
                        max(0, min(w - 1, int(round(float(val[0]) / 1000.0 * w)))),
                        max(0, min(h - 1, int(round(float(val[1]) / 1000.0 * h)))),
                    ), None
                if isinstance(val, dict):
                    if val.get("xy") is not None:
                        src_mid = val.get("_source_media_id")
                        if not state.get("allow_hardcoded_xy", True) and not src_mid:
                            return None, {
                                "kind": "halt",
                                "status": "runtime_error",
                                "reason": "L2_COORD_FORBIDDEN",
                                "detail": "L2 operator 模式禁止通过字典向 `drag` 传入手动数字坐标 `xy`。",
                                "line": lineno,
                            }
                        if src_mid is not None and state.get("latest_media_id") is not None:
                            src_epoch = state.get("frame_epochs", {}).get(str(src_mid))
                            cur_epoch = state.get("page_epoch", 0)
                            if src_epoch is not None and src_epoch != cur_epoch:
                                return None, {
                                    "kind": "action_error",
                                    "reason": "stale_item_xy",
                                    "detail": f"drag 端点 item.xy 来自过期截图 {src_mid}，请重新 extract_items。",
                                }
                    return self._resolve_target_point(
                        exact_text=val.get("exact_text"),
                        intent=val.get("intent"),
                        xy=val.get("xy"),
                        require=None,
                        state=state,
                        eff_max_dec=eff_max_dec,
                        lineno=lineno,
                        deadline=deadline,
                        sleep_fn=sleep_fn,
                    )
                return self._resolve_target_point(
                    exact_text=None,
                    intent=str(val),
                    xy=None,
                    require=None,
                    state=state,
                    eff_max_dec=eff_max_dec,
                    lineno=lineno,
                    deadline=deadline,
                    sleep_fn=sleep_fn,
                )

            p1, err1 = _resolve_endpt(args.get("start"))
            if err1:
                return err1
            p2, err2 = _resolve_endpt(args.get("end"))
            if err2:
                return err2
            assert p1 is not None and p2 is not None
            state["last_before_img"] = state["latest_img"]
            state["last_before_media_id"] = state["latest_media_id"]
            self._invalidate_actions_cache()
            self.driver.drag(
                p1[0], p1[1], p2[0], p2[1],
                hold_ms=int(args.get("hold_ms", 0)),
                duration_ms=int(args.get("duration_ms", 450)),
            )
            after_img, _ = wait_and_settle(
                args.get("wait", "instant"),
                screenshot_fn=self._screenshot_retry,
                sleep_fn=sleep_fn,
                deadline_mono=deadline,
            )
            if after_img is not None:
                mid, _, _ = self.media.save_image(after_img, tag="after_drag")
                self._record_frame(state, after_img, mid, bump_epoch=True)
                sec_halt = self._flag_secure_halt(after_img, lineno)
                if sec_halt:
                    return sec_halt
                act_halt = self._activity_risk_guard(state, after_img, lineno, eff_max_dec)
                if act_halt:
                    return act_halt
            state["stagnant_streak"] = 0
            s_norm = [round(p1[0] / max(1, w) * 1000.0, 1), round(p1[1] / max(1, h) * 1000.0, 1)]
            e_norm = [round(p2[0] / max(1, w) * 1000.0, 1), round(p2[1] / max(1, h) * 1000.0, 1)]
            hook_halt = self._after_action_hook(
                state, "drag", state["recent_steps"][-1], lineno, start_norm=s_norm, end_norm=e_norm
            )
            if hook_halt:
                return hook_halt
            return {"kind": "ok", "value": True}

        if op == "pinch":
            halt = self._consume_action(state, f"pinch({args.get('action')})", eff_max_actions, lineno)
            if halt:
                return halt
            if args.get("center") is not None and not state.get("allow_hardcoded_xy", True):
                return {
                    "kind": "halt",
                    "status": "runtime_error",
                    "reason": "L2_COORD_FORBIDDEN",
                    "detail": "L2 operator 模式禁止向 `pinch` 传入手动坐标 center。",
                    "line": lineno,
                }
            img = state["latest_img"] or self._capture(state, tag="pre_pinch")[0]
            state["last_before_img"] = img
            state["last_before_media_id"] = state["latest_media_id"]
            w, h = img.size
            center = args.get("center") or [500.0, 500.0]
            cx = max(0, min(w - 1, int(round(float(center[0]) / 1000.0 * w))))
            cy = max(0, min(h - 1, int(round(float(center[1]) / 1000.0 * h))))
            self._invalidate_actions_cache()
            try:
                self.driver.pinch(cx, cy, action=str(args.get("action", "zoom_in")), scale=float(args.get("scale", 1.0)))
            except NotImplementedStrategyError as e:
                return {
                    "kind": "halt",
                    "status": "escalated",
                    "reason": "capability_unsupported",
                    "detail": str(e),
                    "line": lineno,
                }
            after_img, _ = wait_and_settle(
                args.get("wait", "instant"),
                screenshot_fn=self._screenshot_retry,
                sleep_fn=sleep_fn,
                deadline_mono=deadline,
            )
            if after_img is not None:
                mid, _, _ = self.media.save_image(after_img, tag="after_pinch")
                self._record_frame(state, after_img, mid, bump_epoch=True)
                sec_halt = self._flag_secure_halt(after_img, lineno)
                if sec_halt:
                    return sec_halt
                act_halt = self._activity_risk_guard(state, after_img, lineno, eff_max_dec)
                if act_halt:
                    return act_halt
            state["stagnant_streak"] = 0
            hook_halt = self._after_action_hook(
                state,
                "pinch",
                state["recent_steps"][-1],
                lineno,
                point_norm=[round(float(center[0]), 1), round(float(center[1]), 1)],
            )
            if hook_halt:
                return hook_halt
            return {"kind": "ok", "value": True}

        if op == "type_text":
            txt = str(args.get("text") or "")
            halt = self._consume_action(state, f"type_text({txt[:18]!r})", eff_max_actions, lineno)
            if halt:
                return halt
            xy_src_mid = args.get("xy_source_media_id")
            if args.get("xy") is not None and not state.get("allow_hardcoded_xy", True) and not xy_src_mid:
                return {
                    "kind": "halt",
                    "status": "runtime_error",
                    "reason": "L2_COORD_FORBIDDEN",
                    "detail": "L2 operator 模式禁止向 `type_text` 传入手动坐标 xy（含变量间接传参），请改用 exact_text / intent。",
                    "line": lineno,
                }
            if xy_src_mid and args.get("xy") is not None:
                src_ep = state["frame_epochs"].get(str(xy_src_mid))
                if src_ep is not None and src_ep != int(state.get("page_epoch", 0)):
                    return {
                        "kind": "action_error",
                        "reason": "stale_item_xy",
                        "detail": (
                            f"拒绝向过期的 item.xy（来自更早一屏 {xy_src_mid}）执行 type_text。"
                            "请先返回对应页或重新获取当前屏目标。"
                        ),
                    }
            state["last_before_img"] = state["latest_img"]
            state["last_before_media_id"] = state["latest_media_id"]
            # Optional focus target before typing (supports xy / exact_text / intent)
            if any(args.get(k) is not None for k in ("xy", "exact_text", "intent")):
                pt, err = self._resolve_target_point(
                    exact_text=args.get("exact_text"),
                    intent=args.get("intent"),
                    xy=args.get("xy"),
                    require=None,
                    state=state,
                    eff_max_dec=eff_max_dec,
                    lineno=lineno,
                    deadline=deadline,
                    sleep_fn=sleep_fn,
                )
                if err is not None:
                    return err
                assert pt is not None
                # Ensure LAN bridge is alive BEFORE focusing input so auto-start won't collapse soft keyboard
                if hasattr(self.driver, "ensure_bridge_ready"):
                    try:
                        self.driver.ensure_bridge_ready(return_to_previous=True, wait_timeout_s=4.0)
                    except Exception:
                        pass
                self._invalidate_actions_cache()
                self.driver.tap(pt[0], pt[1])
                sleep_fn(0.40)
            reused_after_img: Image.Image | None = None
            reused_mid: str | None = None
            if self.actions is not None:
                self._invalidate_actions_cache()
                env = self.actions.type_text(
                    txt,
                    method="gboard_chip",
                    clear_first=False,
                    press_enter=False,
                    wait_after_s=0.35,
                )
                if not env.ok:
                    return {
                        "kind": "action_error",
                        "reason": env.error_code or "type_text_failed",
                        "detail": env.summary or "文本输入失败。",
                    }
                if str(args.get("wait", "instant")).strip().lower() == "instant" and env.screenshot_id:
                    try:
                        reused_after_img = self.media.load_image(str(env.screenshot_id))
                        reused_mid = str(env.screenshot_id)
                    except Exception:
                        reused_after_img = None
                        reused_mid = None
            else:
                return {
                    "kind": "action_error",
                    "reason": "pure_touch_input_unavailable",
                    "detail": "纯触控文本输入管线未挂载，禁止静默回退至 Ctrl+V 粘贴。",
                }
            if reused_after_img is not None and reused_mid is not None:
                # Quick 0-Token settle check after type_text(..., wait="instant"):
                # Search inputs often trigger TextWatcher debounce + RecyclerView collapse at 450-700ms;
                # if the screen is still moving after 0.22s, follow up to 0.95s until settled!
                after_img = reused_after_img
                after_mid = reused_mid
                t_settle_start = time.monotonic()
                for _s_poll in range(3):
                    rem = max(0.0, deadline - time.monotonic())
                    if rem <= 0.05:
                        break
                    sleep_fn(min(0.22, rem))
                    probe_img = self._screenshot_retry()
                    chg_t = compute_masked_change(after_img, probe_img)
                    after_img = probe_img
                    if not chg_t["changed"] or float(chg_t["changed_ratio"]) < 0.02:
                        after_mid, _, _ = self.media.save_image(after_img, tag="after_type")
                        break
                    if (time.monotonic() - t_settle_start) >= 0.70:
                        after_mid, _, _ = self.media.save_image(after_img, tag="after_type")
                        break
                else:
                    after_mid, _, _ = self.media.save_image(after_img, tag="after_type")
                self._record_frame(state, after_img, after_mid, bump_epoch=True)
            else:
                after_img, _ = wait_and_settle(
                    args.get("wait", "instant"),
                    screenshot_fn=self._screenshot_retry,
                    sleep_fn=sleep_fn,
                    deadline_mono=deadline,
                )
                if after_img is not None:
                    mid, _, _ = self.media.save_image(after_img, tag="after_type")
                    self._record_frame(state, after_img, mid, bump_epoch=True)
            if after_img is not None:
                sec_halt = self._flag_secure_halt(after_img, lineno)
                if sec_halt:
                    return sec_halt
                act_halt = self._activity_risk_guard(state, after_img, lineno, eff_max_dec)
                if act_halt:
                    return act_halt
            state["stagnant_streak"] = 0
            hook_halt = self._after_action_hook(state, "type_text", state["recent_steps"][-1], lineno)
            if hook_halt:
                return hook_halt
            return {"kind": "ok", "value": True}

        if op == "press_key":
            kname = str(args.get("name") or "BACK").strip()
            klow = kname.lower()
            if klow not in _PURE_TOUCH_SYSTEM_KEYS:
                return {
                    "kind": "action_error",
                    "reason": "forbidden_non_system_key",
                    "detail": (
                        f"纯触控模式禁止 press_key({kname!r})；仅允许系统导航/物理键 "
                        "BACK / HOME / RECENT / VOLUME_UP / VOLUME_DOWN（提交与删字请直接触控页面或软键盘按键）。"
                    ),
                }
            halt = self._consume_action(state, f"press_key({kname})", eff_max_actions, lineno)
            if halt:
                return halt
            state["last_before_img"] = state["latest_img"]
            state["last_before_media_id"] = state["latest_media_id"]
            self._invalidate_actions_cache()
            self.driver.press_key(klow)
            raw_key_wait = args.get("wait", "instant")
            eff_key_wait = (
                "settle_short"
                if (klow in ("back", "home") and str(raw_key_wait).strip().lower() == "instant")
                else raw_key_wait
            )
            after_img, _ = wait_and_settle(
                eff_key_wait,
                screenshot_fn=self._screenshot_retry,
                sleep_fn=sleep_fn,
                deadline_mono=deadline,
            )
            if after_img is not None:
                mid, _, _ = self.media.save_image(after_img, tag=f"after_key_{kname.lower()}")
                self._record_frame(state, after_img, mid, bump_epoch=True)
                sec_halt = self._flag_secure_halt(after_img, lineno)
                if sec_halt:
                    return sec_halt
                act_halt = self._activity_risk_guard(state, after_img, lineno, eff_max_dec)
                if act_halt:
                    return act_halt
            state["stagnant_streak"] = 0
            hook_halt = self._after_action_hook(state, "press_key", state["recent_steps"][-1], lineno)
            if hook_halt:
                return hook_halt
            return {"kind": "ok", "value": True}

        if op == "wait":
            after_img, _ = wait_and_settle(
                args.get("preset", "instant"),
                screenshot_fn=self._screenshot_retry,
                sleep_fn=sleep_fn,
                deadline_mono=deadline,
            )
            if after_img is not None:
                mid, _, _ = self.media.save_image(after_img, tag="after_wait")
                self._record_frame(state, after_img, mid, bump_epoch=False)
                sec_halt = self._flag_secure_halt(after_img, lineno)
                if sec_halt:
                    return sec_halt
            return {"kind": "ok", "value": True}

        # ---- Group 2: Sensing ----
        if op in ("see", "assert_see", "wait_until"):
            cond = args.get("condition")
            exact = args.get("exact_text")
            if not cond and not exact:
                return {"kind": "action_error", "reason": "empty_condition", "detail": f"{op} 需要提供 condition 或 exact_text。"}

            def _check_once(fresh: bool, *, check_secure_black: bool = True) -> tuple[bool, dict[str, Any] | None]:
                frame_age_s = time.monotonic() - float(state.get("latest_img_ts", 0.0))
                if fresh or state["latest_img"] is None or (not state.get("frame_captured_in_run") and frame_age_s > 1.5):
                    img = self._capture(state, tag="see", allow_reuse_s=0.0 if fresh else 0.35)[0]
                else:
                    img = state["latest_img"]
                if check_secure_black:
                    sec_halt = self._flag_secure_halt(img, lineno)
                    if sec_halt:
                        return False, sec_halt
                if exact and (not cond or str(cond).strip() == str(exact).strip()):
                    st, _ = self._resolve_ocr_exact(img, str(exact))
                    if st in ("unique", "ambiguous"):
                        return True, None
                    if not cond:
                        return False, None
                guard_cfg = self._active_guard(state)
                extra_qs = self._build_hitchhike_questions(guard_cfg)
                is_auth_branch_check = bool(
                    op == "see"
                    and (
                        (cond and _AUTH_BRANCH_QUERY_RE.search(str(cond)))
                        or (exact and _AUTH_BRANCH_QUERY_RE.search(str(exact)))
                    )
                )
                for _g_attempt in range(3):
                    dec_halt = self._consume_decision(state, eff_max_dec, lineno)
                    if dec_halt:
                        return False, dec_halt
                    if cond:
                        cond_s = str(cond).strip()
                        if len(cond_s) <= 4:
                            q = f"当前手机屏幕画面中是否出现并满足「{cond_s}」？"
                        else:
                            q = cond_s
                        if exact and str(exact).strip() and str(exact).strip() not in q:
                            q = f"{q}（同时确认页面中存在文字「{str(exact).strip()}」）"
                    else:
                        q = f"屏幕上是否清晰可见文字「{exact}」？"
                    yes, _, ask_meta = decision_ask(
                        self.decision_client,
                        q,
                        frame=img,
                        model=self.decision_model,
                        check_popup=True,
                        extra_questions=extra_qs or None,
                        recorder=self.recorder,
                    )
                    if ask_meta and ask_meta.get("api_ok") is False:
                        return False, {
                            "kind": "action_error",
                            "reason": "decision_api_error",
                            "detail": f"视觉条件判断 API 调用失败（{q[:60]}）。",
                        }
                    extra_ask_calls = max(0, int((ask_meta or {}).get("api_calls", 1)) - 1)
                    if extra_ask_calls:
                        state["decision_calls"] = int(state.get("decision_calls", 0)) + extra_ask_calls
                    ex_ans = (ask_meta or {}).get("extra_answers") or {}
                    if "guard_watch_hit" in ex_ans and (ex_ans["guard_watch_hit"].get("score") or 0.0) >= 0.70:
                        return False, {
                            "kind": "halt",
                            "status": "escalated",
                            "reason": "guard_watch_hit",
                            "detail": f"搭便车监听守卫命中：{guard_cfg.get('watch')}",
                            "line": lineno,
                        }
                    if "guard_error_page" in ex_ans and (ex_ans["guard_error_page"].get("score") or 0.0) >= 0.72:
                        if guard_cfg.get("error_page") == "retry" and _g_attempt == 0:
                            wait_and_settle("load", screenshot_fn=self._screenshot_retry, sleep_fn=sleep_fn, deadline_mono=deadline)
                            img, _ = self._capture(state, tag="see_err_retry")
                            continue
                        return False, {
                            "kind": "halt",
                            "status": "escalated",
                            "reason": "error_page_detected",
                            "detail": "搭便车异常页守卫检测到断网/加载失败页面。",
                            "line": lineno,
                        }
                    popup_info = (ask_meta or {}).get("popup") or {}
                    if popup_info.get("present"):
                        pkind = popup_info.get("kind")
                        if pkind == "auth_or_risk":
                            if is_auth_branch_check:
                                return yes, None
                            return False, {
                                "kind": "halt",
                                "status": "escalated",
                                "reason": "guard_safety_popup",
                                "detail": "检测到登录/验证码/人机验证/支付确认风控界面，安全红线已自动刹车交权。",
                                "line": lineno,
                            }
                        if pkind == "ad_or_noise":
                            pol_ad = guard_cfg.get("popup_ad")
                            if pol_ad == "ignore":
                                return yes, None
                            if pol_ad == "close" and _g_attempt < 2:
                                self._try_dismiss_ad(state, img, deadline, sleep_fn)
                                img, _ = self._capture(state, tag="after_see_ad_close")
                                continue
                            return False, {
                                "kind": "halt",
                                "status": "escalated",
                                "reason": "ad_popup",
                                "detail": "检测到广告弹窗且未能自动关闭。",
                                "line": lineno,
                            }
                        if pkind == "valuable_benefit":
                            pol_ben = guard_cfg.get("popup_benefit")
                            if pol_ben == "ignore":
                                return yes, None
                            if pol_ben == "close" and _g_attempt < 2:
                                self._try_dismiss_ad(state, img, deadline, sleep_fn)
                                img, _ = self._capture(state, tag="after_see_benefit_close")
                                continue
                            return False, {
                                "kind": "halt",
                                "status": "escalated",
                                "reason": "valuable_benefit_popup",
                                "detail": "弹窗守卫检测到高价值福利/领券弹窗，已暂停交权。",
                                "line": lineno,
                            }
                    return yes, None
                return False, None

            if op == "see":
                yes, err = _check_once(fresh=False)
                if err:
                    return err
                return {"kind": "ok", "value": yes}

            if op == "assert_see":
                yes, err = _check_once(fresh=False)
                if err:
                    return err
                if not yes:
                    return {
                        "kind": "halt",
                        "status": "escalated",
                        "reason": "assert_see_failed",
                        "detail": f"断言失败：画面未满足「{cond or exact}」",
                        "line": lineno,
                    }
                return {"kind": "ok", "value": True}

            # wait_until
            max_s = max(1.0, min(30.0, float(args.get("max_s", 8.0))))
            w_end = min(deadline, time.monotonic() + max_s)
            first = True
            while True:
                yes, err = _check_once(fresh=not first, check_secure_black=True)
                first = False
                if err:
                    return err
                if yes:
                    return {"kind": "ok", "value": True}
                if time.monotonic() >= w_end:
                    return {
                        "kind": "halt",
                        "status": "escalated",
                        "reason": "wait_until_timeout",
                        "detail": f"等待 {max_s:.1f}s 仍未出现「{cond or exact}」",
                        "line": lineno,
                    }
                sleep_fn(min(0.8, max(0.05, w_end - time.monotonic())))

        # ---- Group 4: Offline & Decision Primitives ----
        if op == "ocr_text":
            try:
                imgs = self._hydrate_strict_frames(args.get("images"), param_name="images")
            except ValueError as ve:
                return {"kind": "action_error", "reason": "invalid_frame_arg", "detail": str(ve)}
            paras = ocr_text(imgs, ocr_runner=self._extract_ocr_runner())
            return {"kind": "ok", "value": paras}

        if op == "extract_items":
            dec_halt = self._consume_decision(state, eff_max_dec, lineno)
            if dec_halt:
                return dec_halt
            f_arg = args.get("frame")
            if f_arg is not None:
                try:
                    img = self._hydrate_strict_frame(f_arg, param_name="frame")
                except ValueError as ve:
                    return {"kind": "action_error", "reason": "invalid_frame_arg", "detail": str(ve)}
                src_mid = str(f_arg["__frame__"])
            else:
                if state["latest_img"] is not None and state["latest_media_id"] is not None:
                    img, src_mid = state["latest_img"], str(state["latest_media_id"])
                else:
                    img, src_mid = self._capture(state, tag="extract")
            did = args.get("dedup_id")
            dedup_obj = state["dedupers"].get(did) if did else None
            items, ex_meta = extract_items(
                self.decision_client,
                img,
                dedup=dedup_obj,
                skip_bottom_clipped=bool(args.get("skip_bottom_clipped", True)),
                model=self.decision_model,
                ocr_runner=self._extract_ocr_runner(),
                recorder=self.recorder,
            )
            if ex_meta and ex_meta.get("api_ok") is False:
                return {"kind": "action_error", "reason": "decision_api_error", "detail": "extract_items 决策模型调用失败。"}
            extra_ex_calls = max(0, int((ex_meta or {}).get("api_calls", 1)) - 1)
            if extra_ex_calls:
                state["decision_calls"] = int(state.get("decision_calls", 0)) + extra_ex_calls
            out_rows = []
            for it in items:
                d_row = it.to_dict()
                d_row["_source_media_id"] = src_mid
                out_rows.append(d_row)
            return {"kind": "ok", "value": out_rows}

        if op == "decision_filter":
            dec_halt = self._consume_decision(state, eff_max_dec, lineno)
            if dec_halt:
                return dec_halt
            raw_items = list(args.get("items") or [])
            if not raw_items:
                return {"kind": "ok", "value": []}
            indexed = [(i, it) for i, it in enumerate(raw_items)]
            kept, flt_meta = decision_filter(
                self.decision_client,
                [it for _, it in indexed],
                str(args.get("criteria") or ""),
                model=self.decision_model,
                recorder=self.recorder,
            )
            if flt_meta and flt_meta.get("api_ok") is False:
                return {"kind": "action_error", "reason": "decision_api_error", "detail": "decision_filter 决策模型调用失败。"}
            extra_flt_calls = max(0, int((flt_meta or {}).get("api_calls", 1)) - 1)
            if extra_flt_calls:
                state["decision_calls"] = int(state.get("decision_calls", 0)) + extra_flt_calls
            # Match kept references cleanly back to original indices
            kept_indices: list[int] = []
            used: set[int] = set()
            for k in kept:
                for i, orig in indexed:
                    if i not in used and orig == k:
                        kept_indices.append(i)
                        used.add(i)
                        break
            return {"kind": "ok", "value": kept_indices}

        if op == "decision_pick_images":
            dec_halt = self._consume_decision(state, eff_max_dec, lineno)
            if dec_halt:
                return dec_halt
            raw_in_frames = args.get("frames")
            if raw_in_frames is None:
                raw_frames: list[Any] = []
            elif isinstance(raw_in_frames, list):
                raw_frames = raw_in_frames
            else:
                raw_frames = [raw_in_frames]
            if not raw_frames:
                return {"kind": "ok", "value": {"picked_indices": [], "picked_frames": [], "collages": []}}
            try:
                pils = self._hydrate_strict_frames(raw_frames, param_name="frames")
            except ValueError as ve:
                return {"kind": "action_error", "reason": "invalid_frame_arg", "detail": str(ve)}
            if len(pils) > 1:
                for _ in range(len(pils) - 1):
                    pre_halt = self._consume_decision(state, eff_max_dec, lineno)
                    if pre_halt:
                        return pre_halt
            res = decision_pick_images(
                self.decision_client,
                pils,
                str(args.get("criteria") or ""),
                max_images=args.get("max_images"),
                collage=bool(args.get("collage", True)),
                model=self.decision_model,
                recorder=self.recorder,
            )
            if res.get("api_ok") is False and not res.get("picked_indices"):
                return {"kind": "action_error", "reason": "decision_api_error", "detail": "decision_pick_images 决策模型调用失败。"}
            raw_tag_arg = args.get("tag")
            prefix = str(raw_tag_arg or "picked").strip() or "picked"
            has_explicit_tag = bool(raw_tag_arg and str(raw_tag_arg).strip())
            picked_frames_meta = []
            for pi, idx in enumerate(res["picked_indices"]):
                src = raw_frames[idx]
                if isinstance(src, dict) and "__frame__" in src:
                    mid = str(src["__frame__"])
                    im = self.media.load_image(mid)
                else:
                    im = res["picked_images"][pi]
                    mid, _, _ = self.media.save_image(im, tag=f"{prefix}_{pi}")
                picked_frames_meta.append({"media_id": mid, "width": im.size[0], "height": im.size[1], "tag": f"{prefix}_{pi}"})
            collages_meta = []
            for ci, cim in enumerate(res["collages"]):
                raw_ctag = f"{prefix}_collage_{ci}"
                cmid, cpath, _ = self.media.save_image(cim, tag=raw_ctag)
                snap_tag = self._register_snapshot(state, raw_ctag, cmid, cpath)
                collages_meta.append({"media_id": cmid, "width": cim.size[0], "height": cim.size[1], "tag": snap_tag})
            # When no collage was generated (e.g., 1 frame picked or collage=False), ensure picked frames
            # are reachable via `data.snapshots` so the caller can `read_file(path)` directly.
            if not collages_meta:
                for pi, pf in enumerate(picked_frames_meta):
                    existing = None if has_explicit_tag else self._find_snapshot_tag_by_media_id(state, pf["media_id"])
                    if existing is not None:
                        pf["tag"] = existing
                    else:
                        pf["tag"] = self._register_snapshot(state, f"{prefix}_{pi}", pf["media_id"])
            return {
                "kind": "ok",
                "value": {
                    "picked_indices": res["picked_indices"],
                    "picked_frames": picked_frames_meta,
                    "collages": collages_meta,
                },
            }

        if op == "decision_ask":
            dec_halt = self._consume_decision(state, eff_max_dec, lineno)
            if dec_halt:
                return dec_halt
            fr = None
            text_ctx = args.get("text_context")
            if args.get("frame") is not None:
                try:
                    fr = self._hydrate_strict_frame(args.get("frame"), param_name="frame")
                except ValueError as ve:
                    return {"kind": "action_error", "reason": "invalid_frame_arg", "detail": f"{ve}（签名：decision_ask(question, frame=None, text_context=None)）"}
            elif not text_ctx:
                reuse_s = 0.35 if state.get("frame_captured_in_run") else 0.0
                fr, _ = self._capture(state, tag="decision_ask", allow_reuse_s=reuse_s)
                sec_halt = self._flag_secure_halt(fr, lineno)
                if sec_halt:
                    return sec_halt
            yes, _, da_meta = decision_ask(
                self.decision_client,
                str(args.get("question") or ""),
                frame=fr,
                text_context=text_ctx,
                model=self.decision_model,
                recorder=self.recorder,
            )
            if da_meta and da_meta.get("api_ok") is False:
                return {"kind": "action_error", "reason": "decision_api_error", "detail": "decision_ask 决策模型调用失败。"}
            extra_da = max(0, int((da_meta or {}).get("api_calls", 1)) - 1)
            if extra_da:
                state["decision_calls"] = int(state.get("decision_calls", 0)) + extra_da
            return {"kind": "ok", "value": yes}

        if op == "decision_choose":
            dec_halt = self._consume_decision(state, eff_max_dec, lineno)
            if dec_halt:
                return dec_halt
            fr = None
            text_ctx = args.get("text_context")
            if args.get("frame") is not None:
                try:
                    fr = self._hydrate_strict_frame(args.get("frame"), param_name="frame")
                except ValueError as ve:
                    return {"kind": "action_error", "reason": "invalid_frame_arg", "detail": f"{ve}（签名：decision_choose(question, choices, frame=None, text_context=None)）"}
            elif not text_ctx:
                reuse_s = 0.35 if state.get("frame_captured_in_run") else 0.0
                fr, _ = self._capture(state, tag="decision_choose", allow_reuse_s=reuse_s)
                sec_halt = self._flag_secure_halt(fr, lineno)
                if sec_halt:
                    return sec_halt
            picked, _, dc_meta = decision_choose(
                self.decision_client,
                str(args.get("question") or ""),
                args.get("choices") or [],
                frame=fr,
                text_context=text_ctx,
                model=self.decision_model,
                recorder=self.recorder,
            )
            if dc_meta and dc_meta.get("api_ok") is False:
                return {"kind": "action_error", "reason": "decision_api_error", "detail": "decision_choose 决策模型调用失败。"}
            return {"kind": "ok", "value": picked}

        if op == "distill":
            dec_halt = self._consume_decision(state, eff_max_dec, lineno)
            if dec_halt:
                return dec_halt
            raw_in = args.get("inputs")
            raw_in_list = raw_in if isinstance(raw_in, list) else ([raw_in] if raw_in is not None else [])
            hyd = self._hydrate_arg(raw_in_list)
            d = distill(
                self.decision_client,
                hyd,
                str(args.get("topic") or ""),
                max_images=args.get("max_images", 3),
                pick_images=bool(args.get("pick_images", False)),
                collage=True,
                model=self.decision_model,
                ocr_runner=self._extract_ocr_runner(),
                recorder=self.recorder,
                allow_path_strings=False,
            )
            if d.get("api_ok") is False:
                return {"kind": "action_error", "reason": "decision_api_error", "detail": "distill 决策模型调用失败。"}
            extra_distill_calls = max(0, int((d.get("meta") or {}).get("api_calls", 1)) - 1)
            if extra_distill_calls:
                state["decision_calls"] = int(state.get("decision_calls", 0)) + extra_distill_calls
            collage_mids = []
            collage_tags = []
            for ci, cim in enumerate(d.get("collages") or []):
                raw_ctag = f"distill_collage_{ci}"
                cmid, cpath, _ = self.media.save_image(cim, tag=raw_ctag)
                snap_tag = self._register_snapshot(state, raw_ctag, cmid, cpath)
                collage_mids.append(cmid)
                collage_tags.append(snap_tag)
            img_refs = [x for x in raw_in_list if isinstance(x, dict) and "__frame__" in x]
            picked_mids = []
            picked_tags = []
            for pi, idx in enumerate(d.get("picked_image_indices") or []):
                if 0 <= idx < len(img_refs):
                    pmid = str(img_refs[idx]["__frame__"])
                    picked_mids.append(pmid)
                    if bool(args.get("pick_images", False)) and not collage_mids:
                        existing = self._find_snapshot_tag_by_media_id(state, pmid)
                        if existing is not None:
                            picked_tags.append(existing)
                        else:
                            picked_tags.append(self._register_snapshot(state, f"distill_picked_{pi}", pmid))
            raw_p_cnt = int(d.get("raw_paragraph_count") or 0)
            kept_p_cnt = int(d.get("kept_paragraph_count") or 0)
            val_out: dict[str, Any] = {
                "topic": d["topic"],
                "useful_paragraphs": d["useful_paragraphs"],
                "kept_paragraph_count": kept_p_cnt,
                "raw_paragraph_count": raw_p_cnt,
                "picked_media_ids": picked_mids,
                "collage_media_ids": collage_mids,
            }
            if collage_tags or picked_tags:
                val_out["snapshot_tags"] = collage_tags or picked_tags
            if kept_p_cnt == 0 and img_refs:
                val_out["note"] = (
                    "OCR 段落全部与主题无关或正文在实拍图片中；如需检查实拍图细节，可传 pick_images=True 或直接 read_file 对应快照。"
                    if raw_p_cnt > 0
                    else "未从输入图片识别到可用文字段落，建议直接 read_file 查看原图或传 pick_images=True。"
                )
            return {
                "kind": "ok",
                "value": val_out,
            }

        return {"kind": "action_error", "reason": "unknown_rpc", "detail": f"未知 RPC 指令: {op}"}
