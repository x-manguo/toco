"""Shell B standalone AndroidWorld agent powered by Vertex AI gemini-4-hydrogen + Toco tools.

Pure-vision mobile GUI control:
- Communicates with the Android emulator exclusively through Toco's HAL (`AdbDriver` +
  `EmulatorGrpcClipboard`) and Toco's unified `[0..1000]` normalized visual toolset.
- Never reads AndroidWorld's hidden A11y tree, task parameters, or app databases.
- Preserves lossless full-resolution PNG screenshots (`1080x2400`) inside a sliding
  recent-image window while allowing on-demand lossless reload via `view_image(media_id)`.
"""
from __future__ import annotations

import base64
import copy
from dataclasses import dataclass, field
import io
import json
import random
import threading
import time
from typing import Any, Callable

import requests

from toco.core.types import A3Spec, Locator, ResultEnvelope, TocoValidationError
from toco.hosts.mcp_server import _strip_pixel_fields
from toco.runtime.controller import TocoRuntime


SYSTEM_INSTRUCTION = """You are Toco, an expert autonomous Android GUI agent operating a Pixel 6 smartphone via visual screenshots and touch/key actions.

## Coordinate & Perception Rules
1. Every coordinate `(x, y)` and bounding box `[x0, y0, x1, y1]` uses unified normalized `[0..1000] x [0..1000]` space: top-left is `(0, 0)`, bottom-right is `(1000, 1000)`, center is `(500, 500)`.
2. Every action tool returns the latest lossless screenshot (`screenshot_id` = `media_id`). Always inspect the returned screenshot carefully before choosing your next action.
3. For `tap` / `double_tap` / `long_press`:
   - You can pass normalized coordinates `x, y` directly for clear, unambiguous targets. Use `double_tap` (1 step) whenever an element or map needs a genuine double-tap.
   - For ultra-precise clicking on dense layouts, tiny controls, or map landmarks/intersections, call `crop_zoom(x0, y0, x1, y1)` first and then pass `coord_frame="<crop_zoom screenshot_id>"` together with `(x, y)` in `[0..1000]` **inside that zoomed image** — Toco automatically maps your local zoom coordinates back to sub-pixel full-screen coordinates with zero mental math!
   - For small icons, dense list rows, checkboxes, or high-stakes buttons (Save/Delete/Confirm), you can also pass structured A3 visual descriptions (`visual_appearance` + `relative_anchor`, optionally `verify_target=True`) so Decision-1 zooms in and pinpoints/verifies the exact hit point.
4. For `type_text`:
   - Default `method="clipboard_ctrl_v"` writes UTF-8 text (supports Unicode/diacritics, symbols, quotes, and multiline `\n`) via clipboard and pastes with `Ctrl+V`. You can optionally pass `x, y` (and `coord_frame`) or A3 fields to tap/focus the input field first, `clear_first=True` to select-all and clear existing text before typing, and `press_enter=True` if submitting a search/form.
   - While the soft keyboard is open, visible fields in the upper screen can still be tapped and the upper area can still be scrolled without dismissing the keyboard after every field. Only when lower fields or Save/OK buttons are hidden by the keyboard, pass `hide_keyboard=True` on `type_text` (safely dismisses IME only when visible) or scroll the upper viewport.
   - If an app ignores `Ctrl+V` (the returned screenshot shows text did not appear), explicitly retry with `method="gboard_chip"` once the keyboard is visible.
   - Always check the returned screenshot to confirm the exact characters appeared!
5. Opening apps:
   - Use `open_app(app_name)` whenever you want to open an app (automatically waits for the app to load before returning the screenshot — prefer this over searching the App Drawer unless `open_app` fails).
   - If you ever need the App Drawer manually, swipe up quickly from Home (`swipe(direction="up", distance=0.6, duration_ms=160)`).
   - Use `press_key("home")` to return Home or `press_key("recent")` to switch between open apps during cross-app tasks.
6. Precision & inspection tools:
   - `crop_zoom(x0, y0, x1, y1)`: read-only lossless HD zoom for tiny text, small controls, or detailed regions — and its returned `screenshot_id` can be passed as `coord_frame` into `tap`/`double_tap`/`long_press`/`type_text`/`touch_down`/`touch_move` to tap accurately inside the zoomed image (even chained double zooms).
   - `record_video(duration_s, fps)`: capture a continuous MP4 screen video clip (up to 30s) in one step — ideal for watching playing videos, changing captions/frames, fleeting toasts, or animations without missing frames between turns.
   - `view_image(media_id)`: read-only reload of any earlier screenshot in lossless full resolution.
   - `run_python(code, media_id)`: read-only Python sandbox for arithmetic, date calculations, string/data filtering, or sampling exact pixel colors.
   - `touch_down` / `touch_move` / `touch_up`: continuous drag-and-drop, reordering, sliders, or map dragging.

## Multi-Step & Cross-App Discipline
- Read the user's goal word-for-word. Pay strict attention to exact spelling, capitalization, diacritics, file names, amounts, dates, ordering, and filter conditions.
- Note that the device's system date/time is the ground-truth "today" (check the status bar, clock, or calendar on device when resolving relative dates).
- For tasks that read data from an image or document and create or update multiple items in another app:
  1. Read ALL of the source content first (scroll to the bottom so nothing is missed; `crop_zoom` if small print is unclear).
  2. Write down the complete extracted item checklist in your reasoning before switching apps.
  3. As you add/edit/delete each item, keep track of completed vs remaining items and verify each item is actually saved.
- Never give up prematurely on an unfamiliar app UI — explore menus (`⋮`, `≡`, `+`, bottom tabs, long-press on list items) methodically.
- Call `finish_task(status="completed", answer=..., summary=...)` ONLY AFTER visually verifying that every single requirement of the goal is completely satisfied on screen. If the goal asks a question (information retrieval), pass the concise exact answer in `answer`.
"""


def build_vertex_tool_declarations(
    *,
    include_open_app: bool = False,
    preserve_clipboard: bool = False,
) -> list[dict[str, Any]]:
    """Build Gemini Vertex AI FunctionDeclarations matching Toco's [0..1000] contract."""
    decls: list[dict[str, Any]] = [
                {
                    "name": "observe",
                    "description": "Capture the latest lossless screenshot and foreground app info (read-only).",
                    "parameters": {"type": "OBJECT", "properties": {}},
                },
                {
                    "name": "tap",
                    "description": (
                        "Tap a UI target and return the updated screenshot. Either pass normalized "
                        "coordinates (x, y) in [0..1000] (optionally with `coord_frame` set to a `crop_zoom` "
                        "screenshot_id so (x, y) are local [0..1000] coordinates inside that zoomed crop), "
                        "OR pass visual_appearance + relative_anchor to invoke Decision-1 visual localization. "
                        "Set verify_target=True for high-stakes or tiny targets."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "x": {"type": "NUMBER", "description": "Normalized X coordinate in [0..1000]."},
                            "y": {"type": "NUMBER", "description": "Normalized Y coordinate in [0..1000]."},
                            "coord_frame": {"type": "STRING", "description": "Optional screenshot_id from crop_zoom; interprets (x, y) inside that zoomed crop."},
                            "visual_appearance": {"type": "STRING", "description": "Visible text/icon/color/shape of target."},
                            "relative_anchor": {"type": "STRING", "description": "Surrounding layout/row/screen region anchor."},
                            "click_target_hint": {"type": "STRING", "description": "Optional exact sub-region to click."},
                            "verify_target": {"type": "BOOLEAN", "description": "Double-check hit point with Decision-1 before tapping."},
                            "wait_after_s": {"type": "NUMBER", "description": "Seconds to wait after tap before screenshot (default 0.5)."},
                        },
                    },
                },
                {
                    "name": "double_tap",
                    "description": (
                        "Double-tap a UI target in 1 atomic action (guaranteed within Android's double-tap window) "
                        "and return the updated screenshot. Accepts (x, y) in [0..1000] (optionally with coord_frame "
                        "from crop_zoom) or visual_appearance + relative_anchor."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "x": {"type": "NUMBER"},
                            "y": {"type": "NUMBER"},
                            "coord_frame": {"type": "STRING"},
                            "visual_appearance": {"type": "STRING"},
                            "relative_anchor": {"type": "STRING"},
                            "interval_ms": {"type": "INTEGER", "description": "Gap between the two taps in ms (default 80)."},
                            "wait_after_s": {"type": "NUMBER"},
                        },
                    },
                },
                {
                    "name": "long_press",
                    "description": "Long-press a UI target (for selection mode, context menus, reordering). Accepts (x, y) in [0..1000] (optionally with coord_frame from crop_zoom) or visual_appearance + relative_anchor.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "x": {"type": "NUMBER"},
                            "y": {"type": "NUMBER"},
                            "coord_frame": {"type": "STRING"},
                            "visual_appearance": {"type": "STRING"},
                            "relative_anchor": {"type": "STRING"},
                            "duration_ms": {"type": "INTEGER", "description": "Hold duration in ms (default 800)."},
                            "wait_after_s": {"type": "NUMBER"},
                        },
                    },
                },
                {
                    "name": "swipe",
                    "description": (
                        "Swipe/scroll the screen. IMPORTANT: `direction` is FINGER movement direction, NOT scroll direction — "
                        "e.g. to scroll DOWN to read lower content / next page, pass direction='up' (finger pushes upward); "
                        "to scroll UP back to the top of a page, pass direction='down' (finger pulls downward). "
                        "Alternatively pass explicit normalized start_x, start_y, end_x, end_y in [0..1000]. "
                        "When dragging a slider to its absolute minimum or maximum, start on the slider and drag past "
                        "the track end toward the screen edge (e.g. x=10 or x=990) so the system clamps to the exact extreme. "
                        "Use duration_ms=350 (default) for controlled list scrolling, or duration_ms=160 for fast app-drawer/notification pulls."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "direction": {"type": "STRING", "enum": ["up", "down", "left", "right"]},
                            "distance": {"type": "NUMBER"},
                            "start_x": {"type": "NUMBER"},
                            "start_y": {"type": "NUMBER"},
                            "end_x": {"type": "NUMBER"},
                            "end_y": {"type": "NUMBER"},
                            "duration_ms": {"type": "INTEGER"},
                            "wait_after_s": {"type": "NUMBER"},
                        },
                    },
                },
                {
                    "name": "type_text",
                    "description": (
                        "Input UTF-8 text (supports accents, multiline \\n, $, quotes) into a text field. "
                        "Optionally pass (x, y) (with optional coord_frame) or visual_appearance+relative_anchor to tap/focus the field first. "
                        "Default method='clipboard_ctrl_v' (fast clipboard + Ctrl+V); if an app ignores Ctrl+V, "
                        "pass method='gboard_chip' when the Gboard keyboard is visible. "
                        + (
                            "Automatically saves and restores any pre-existing system clipboard content after typing, "
                            "so typing never overwrites text already copied to the clipboard. "
                            if preserve_clipboard
                            else ""
                        )
                        + "Tip: while keyboard is open, visible upper fields can still be tapped/scrolled directly; "
                        "set hide_keyboard=True only when lower fields or Save buttons are hidden and you want to safely dismiss the keyboard in the same step."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "text": {"type": "STRING", "description": "Exact text to type/paste."},
                            "method": {"type": "STRING", "enum": ["clipboard_ctrl_v", "gboard_chip"]},
                            "x": {"type": "NUMBER"},
                            "y": {"type": "NUMBER"},
                            "coord_frame": {"type": "STRING"},
                            "visual_appearance": {"type": "STRING"},
                            "relative_anchor": {"type": "STRING"},
                            "clear_first": {"type": "BOOLEAN", "description": "Select-all and delete existing text before inputting."},
                            "press_enter": {"type": "BOOLEAN", "description": "Press Enter after inputting."},
                            "hide_keyboard": {"type": "BOOLEAN", "description": "Safely dismiss soft keyboard after typing (only if IME is actually visible)."},
                            "wait_after_s": {"type": "NUMBER"},
                        },
                        "required": ["text"],
                    },
                },
                {
                    "name": "press_key",
                    "description": "Press an Android hardware/system key: back, home, enter, delete, recent, tab, escape, volume_up, volume_down.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "key": {"type": "STRING"},
                            "wait_after_s": {"type": "NUMBER"},
                        },
                        "required": ["key"],
                    },
                },
                {
                    "name": "wait",
                    "description": "Wait for loading/animations/recording and capture a refreshed screenshot.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "seconds": {"type": "NUMBER", "description": "Seconds to wait (0.2..15.0, default 1.5)."},
                        },
                    },
                },
                {
                    "name": "record_video",
                    "description": (
                        "Record a continuous lightweight MP4 video clip of the live screen for `duration_s` seconds "
                        "(1.0..30.0s, default 10.0s) and attach the video directly alongside the final screenshot. "
                        "Use this whenever watching a playing video, sequential on-screen text/captions, fleeting toasts, "
                        "or dynamic animations so you see every frame in a single step."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "duration_s": {"type": "NUMBER", "description": "Seconds to record (1.0..30.0, default 10.0)."},
                            "fps": {"type": "NUMBER", "description": "Capture frame rate (1.0..4.0, default 2.0)."},
                        },
                    },
                },
                {
                    "name": "crop_zoom",
                    "description": (
                        "Read-only: crop and upscale a normalized [x0, y0, x1, y1] (0..1000) region from the latest "
                        "(or specified media_id, including a previous crop_zoom id for chained zoom) lossless screenshot. "
                        "Use this whenever reading dense data tables, small print/numbers in PDFs or web pages, or targeting "
                        "tiny controls and dense lists so you never guess from a full-screen thumbnail. "
                        "The returned screenshot_id can be passed as `coord_frame` into tap/double_tap/long_press/type_text/touch_down/touch_move "
                        "to click directly in the zoomed image's [0..1000] space with high precision."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "x0": {"type": "NUMBER"},
                            "y0": {"type": "NUMBER"},
                            "x1": {"type": "NUMBER"},
                            "y1": {"type": "NUMBER"},
                            "media_id": {"type": "STRING"},
                        },
                        "required": ["x0", "y0", "x1", "y1"],
                    },
                },
                {
                    "name": "view_image",
                    "description": "Read-only: reload any previously captured screenshot (by media_id / screenshot_id) in lossless full resolution.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "media_id": {"type": "STRING"},
                        },
                        "required": ["media_id"],
                    },
                },
                {
                    "name": "locate",
                    "description": "Read-only: locate a UI element using Decision-1 without clicking it, returning normalized [x, y] and a crosshair preview image.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "visual_appearance": {"type": "STRING"},
                            "relative_anchor": {"type": "STRING"},
                            "click_target_hint": {"type": "STRING"},
                            "verify_target": {"type": "BOOLEAN"},
                        },
                        "required": ["visual_appearance", "relative_anchor"],
                    },
                },
                {
                    "name": "run_python",
                    "description": (
                        "Read-only: isolated Python computation & image-analysis sandbox (no network/disk/shell; "
                        "host wall clock disabled — infer dates from the device screen). "
                        "Pre-injected: lossless PIL `img` (plus `Image`, `ImageDraw`, `ImageStat`, `ImageChops`, "
                        "`ImageFilter`, `ImageOps`), `np`, `[0..1000]` helpers (`norm_to_px`, `px_to_norm`, "
                        "`crop_norm`, `sample_rgb`, `sample_hex`, `rgb_distance`), plus `math`, `statistics`, "
                        "`Decimal`, `datetime`, `calendar`, `re`, `json`, `collections`, `itertools`, `colorsys`. "
                        "Assign `result` or `print(...)` to inspect output (optionally assign a PIL Image to `out_img` to return an image)."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "code": {"type": "STRING"},
                            "media_id": {"type": "STRING"},
                        },
                        "required": ["code"],
                    },
                },
                {
                    "name": "touch_down",
                    "description": "Streaming touch: press and hold without releasing; returns touch_id and live screenshot (default 60s TTL). Supports coord_frame from crop_zoom.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "x": {"type": "NUMBER"},
                            "y": {"type": "NUMBER"},
                            "coord_frame": {"type": "STRING"},
                            "visual_appearance": {"type": "STRING"},
                            "relative_anchor": {"type": "STRING"},
                            "hold_wait_s": {"type": "NUMBER"},
                            "ttl_ms": {"type": "INTEGER", "description": "Auto-release watchdog TTL in ms (default 60000)."},
                        },
                    },
                },
                {
                    "name": "touch_move",
                    "description": "Streaming touch: move active held finger to (x, y) (supports coord_frame) or by (direction, distance_norm) without releasing.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "touch_id": {"type": "STRING"},
                            "x": {"type": "NUMBER"},
                            "y": {"type": "NUMBER"},
                            "coord_frame": {"type": "STRING"},
                            "direction": {"type": "STRING", "enum": ["up", "up_right", "right", "down_right", "down", "down_left", "left", "up_left"]},
                            "distance_norm": {"type": "NUMBER"},
                            "steps": {"type": "INTEGER"},
                        },
                        "required": ["touch_id"],
                    },
                },
                {
                    "name": "touch_up",
                    "description": "Streaming touch: release the held finger and return the final screenshot.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "touch_id": {"type": "STRING"},
                            "cancel": {"type": "BOOLEAN"},
                        },
                    },
                },
                {
                    "name": "finish_task",
                    "description": "Declare the task completed (after visually verifying all requirements) or infeasible. For information-retrieval/QA tasks, put the exact answer in `answer`.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "status": {"type": "STRING", "enum": ["completed", "infeasible"]},
                            "answer": {"type": "STRING", "description": "Optional exact answer string for QA/information-retrieval tasks."},
                            "summary": {"type": "STRING", "description": "Concise summary of verified final state."},
                        },
                        "required": ["status", "summary"],
                    },
                },
    ]
    if include_open_app:
        decls.insert(
            1,
            {
                "name": "open_app",
                "description": (
                    "Launch an installed Android app directly by name (e.g. 'Settings', 'Chrome', 'Files', 'Clock') "
                    "and wait for it to load before returning the updated screenshot. "
                    "Prefer this over searching the App Drawer."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "app_name": {"type": "STRING", "description": "Human-readable app name or package name."},
                        "wait_after_s": {
                            "type": "NUMBER",
                            "description": "Seconds to wait for the app to finish launching before screenshot (default 2.0).",
                        },
                    },
                    "required": ["app_name"],
                },
            },
        )
    return [{"functionDeclarations": decls}]


from benchmarks.vertex_client import VertexGemini4Client, VertexTokenManager, _merge_sse_chunks


def _build_locator_from_args(args: dict[str, Any]) -> Locator:
    x = args.get("x")
    y = args.get("y")
    coord_frame = args.get("coord_frame")
    va = args.get("visual_appearance")
    ra = args.get("relative_anchor")
    hint = args.get("click_target_hint")

    if va and ra:
        return Locator(
            kind="vision",
            a3=A3Spec(
                visual_appearance=str(va),
                relative_anchor=str(ra),
                click_target_hint=str(hint) if hint else None,
            ),
        )
    if va:
        return Locator(kind="vision", instruction=str(va))
    if x is not None and y is not None:
        return Locator(
            kind="coord",
            x=float(x),
            y=float(y),
            coord_frame=str(coord_frame) if coord_frame else None,
        )
    raise TocoValidationError("Provide either (x, y) in [0..1000] or (visual_appearance + relative_anchor).")


@dataclass
class AgentRunResult:
    finished: bool
    status: str  # "completed" | "infeasible" | "max_steps" | "error"
    answer: str | None = None
    summary: str = ""
    action_steps: int = 0
    llm_turns: int = 0
    elapsed_s: float = 0.0
    prompt_tokens: int = 0
    output_tokens: int = 0
    thought_tokens: int = 0
    decision_calls: int = 0
    decision_cost_usd: float = 0.0
    trace: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


_READONLY_TOOLS = frozenset({"observe", "crop_zoom", "view_image", "locate", "run_python"})


class TocoVertexAgent:
    """Multi-turn Vertex gemini-4-hydrogen agent executing via TocoRuntime."""

    def __init__(
        self,
        runtime: TocoRuntime,
        llm_client: VertexGemini4Client,
        *,
        keep_recent_images: int = 6,
        open_app_fn: Callable[[str], dict[str, Any]] | None = None,
        clipboard_bridge: Any | None = None,
    ):
        self.rt = runtime
        self.llm = llm_client
        self.keep_recent_images = max(2, int(keep_recent_images))
        self._open_app_fn = open_app_fn
        self._clipboard_bridge = clipboard_bridge
        preserve_clip = clipboard_bridge is not None and callable(
            getattr(clipboard_bridge, "get_clipboard", None)
        )
        self._preserve_clipboard = preserve_clip
        self._tools = build_vertex_tool_declarations(
            include_open_app=open_app_fn is not None,
            preserve_clipboard=preserve_clip,
        )
        finish_decls = [
            d for d in self._tools[0]["functionDeclarations"] if d["name"] == "finish_task"
        ]
        self._finish_only_tools = [{"functionDeclarations": finish_decls}]

    def _encode_png_b64(self, media_id: str) -> str | None:
        try:
            b64, _ = self.rt.media.encode_for_mcp(
                media_id,
                max_edge=0,  # full-res lossless PNG (1080x2400)
                fmt="png",
                max_bytes=0,
            )
            return b64
        except Exception:
            return None

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """Execute one Toco tool; return `(json_response_dict, optional_screenshot_media_id)`."""
        args = dict(args or {})
        try:
            if name == "observe":
                env = self.rt.readonly.observe()
            elif name == "open_app":
                if self._open_app_fn is None:
                    return ({"ok": False, "status": "error", "error": "open_app is not enabled in this runtime."}, None)
                app_name = str(args.get("app_name") or "").strip()
                if not app_name:
                    raise TocoValidationError("`open_app` requires a non-empty `app_name`.")
                wait_after_s = max(0.0, min(6.0, float(args.get("wait_after_s", 2.0))))
                t0_open = time.perf_counter()
                with self.rt.recorder.span(
                    kind="tool",
                    name="open_app",
                    input_data={"app_name": app_name, "wait_after_s": wait_after_s},
                ) as sp:
                    with self.rt.gate.acquire(reason="open_app"):
                        self.rt.frame_cache.invalidate()
                        launch_info = self._open_app_fn(app_name)
                    if wait_after_s > 0:
                        time.sleep(wait_after_s)
                    self.rt.frame_cache.invalidate()
                    obs_env = self.rt.readonly.observe()
                    fg_pkg = (obs_env.data or {}).get("foreground_package")
                    summary = f"已启动应用 {app_name}（等待 {wait_after_s:.1f}s，前台={fg_pkg}）"
                    data = {
                        "app_name": app_name,
                        "wait_after_s": wait_after_s,
                        **(launch_info if isinstance(launch_info, dict) else {}),
                        "foreground_package": fg_pkg,
                        "foreground_activity": (obs_env.data or {}).get("foreground_activity"),
                    }
                    env = ResultEnvelope(
                        ok=True,
                        status="ok",
                        run_id=sp.run_id,
                        tool="open_app",
                        summary=summary,
                        data=data,
                        screenshot_id=obs_env.screenshot_id,
                        screenshot_path=obs_env.screenshot_path,
                        duration_ms=round((time.perf_counter() - t0_open) * 1000.0, 2),
                    )
                    sp.status = "ok"
                    sp.summary = summary
                    sp.output = data
                    sp.artifacts = {"screenshot_id": obs_env.screenshot_id}
            elif name == "tap":
                loc = _build_locator_from_args(args)
                env = self.rt.actions.tap(
                    loc,
                    wait_after_s=float(args.get("wait_after_s", 0.5)),
                    verify_target=bool(args.get("verify_target", False)),
                )
            elif name == "double_tap":
                loc = _build_locator_from_args(args)
                env = self.rt.actions.double_tap(
                    loc,
                    interval_ms=int(args.get("interval_ms", 80)),
                    wait_after_s=float(args.get("wait_after_s", 0.5)),
                )
            elif name == "long_press":
                loc = _build_locator_from_args(args)
                env = self.rt.actions.long_press(
                    loc,
                    duration_ms=int(args.get("duration_ms", 800)),
                    wait_after_s=float(args.get("wait_after_s", 0.5)),
                )
            elif name == "swipe":
                env = self.rt.actions.swipe(
                    start_x=args.get("start_x"),
                    start_y=args.get("start_y"),
                    end_x=args.get("end_x"),
                    end_y=args.get("end_y"),
                    direction=args.get("direction"),
                    distance=float(args.get("distance", 0.5)),
                    duration_ms=int(args.get("duration_ms", 350)),
                    wait_after_s=float(args.get("wait_after_s", 0.5)),
                )
            elif name == "type_text":
                loc = None
                if any(args.get(k) is not None for k in ("x", "y", "visual_appearance", "relative_anchor")):
                    loc = _build_locator_from_args(args)
                method = str(args.get("method") or "clipboard_ctrl_v")
                wait_after_s = float(args.get("wait_after_s", 0.4))
                saved_clip: str | None = None
                if self._preserve_clipboard and self._clipboard_bridge is not None:
                    try:
                        saved_clip = self._clipboard_bridge.get_clipboard()
                    except Exception:
                        saved_clip = None
                try:
                    env = self.rt.actions.type_text(
                        str(args["text"]),
                        method=method,  # type: ignore[arg-type]
                        locator=loc,
                        clear_first=bool(args.get("clear_first", False)),
                        press_enter=bool(args.get("press_enter", False)),
                        hide_keyboard=bool(args.get("hide_keyboard", False)),
                        wait_after_s=wait_after_s,
                    )
                finally:
                    if saved_clip is not None and self._clipboard_bridge is not None:
                        if wait_after_s < 0.15:
                            time.sleep(0.15)
                        try:
                            self._clipboard_bridge.set_clipboard(saved_clip)
                        except Exception:
                            pass
            elif name == "press_key":
                env = self.rt.actions.press_key(
                    str(args["key"]),
                    wait_after_s=float(args.get("wait_after_s", 0.45)),
                )
            elif name == "wait":
                secs = max(0.2, min(15.0, float(args.get("seconds", 1.5))))
                env = self.rt.actions.wait(seconds=secs)
            elif name == "record_video":
                dur = max(1.0, min(30.0, float(args.get("duration_s", 10.0))))
                fps = max(1.0, min(4.0, float(args.get("fps", 2.0))))
                env = self.rt.readonly.record_video(duration_s=dur, fps=fps, max_edge=720)
            elif name == "crop_zoom":
                env = self.rt.readonly.crop_zoom(
                    [float(args["x0"]), float(args["y0"]), float(args["x1"]), float(args["y1"])],
                    media_id=args.get("media_id"),
                    upscale_to=900,
                )
            elif name == "view_image":
                env = self.rt.readonly.view_image(str(args["media_id"]))
            elif name == "locate":
                loc = _build_locator_from_args(args)
                env = self.rt.readonly.locate(
                    loc,
                    verify_target=bool(args.get("verify_target", False)),
                )
            elif name == "run_python":
                env = self.rt.readonly.run_python(
                    str(args["code"]),
                    media_id=args.get("media_id"),
                    timeout_s=5.0,
                    allow_host_clock=False,
                )
            elif name == "touch_down":
                loc = _build_locator_from_args(args)
                env = self.rt.actions.touch_down(
                    loc,
                    hold_wait_s=float(args.get("hold_wait_s", 0.55)),
                    ttl_ms=int(args.get("ttl_ms", 60000)),
                )
            elif name == "touch_move":
                loc = None
                if any(args.get(k) is not None for k in ("x", "y", "visual_appearance", "relative_anchor")):
                    loc = _build_locator_from_args(args)
                env = self.rt.actions.touch_move(
                    str(args["touch_id"]),
                    locator=loc,
                    direction=args.get("direction"),
                    distance_norm=args.get("distance_norm"),
                    steps=int(args.get("steps", 3)),
                )
            elif name == "touch_up":
                env = self.rt.actions.touch_up(
                    args.get("touch_id"),
                    cancel=bool(args.get("cancel", False)),
                )
            else:
                return ({"ok": False, "error": f"Unknown tool: {name}"}, None)
        except Exception as exc:
            return ({"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}"}, None)

        payload = env.model_dump(exclude_none=True)
        payload = _strip_pixel_fields(payload)
        # Keep response concise yet informative
        payload.pop("artifacts", None)
        media_id = env.screenshot_id
        return payload, media_id

    def _prune_old_images(self, contents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep full-res lossless PNGs for the latest `keep_recent_images` visual turns; prune older inlineData bytes."""
        # Collect indices of all inlineData slots across contents (oldest -> newest)
        image_slots: list[tuple[int, int, int | None, str, str]] = []
        for ci, msg in enumerate(contents):
            for pi, part in enumerate(msg.get("parts", [])):
                if "inlineData" in part:
                    mid = str(part.get("_media_id", ""))
                    mime = str((part.get("inlineData") or {}).get("mimeType", "image/png"))
                    image_slots.append((ci, pi, None, mid, mime))
                elif "functionResponse" in part:
                    fr = part["functionResponse"]
                    resp_d = fr.get("response") or {}
                    fr_mid = str(resp_d.get("screenshot_id", ""))
                    fr_vid = str((resp_d.get("data") or {}).get("video_id", ""))
                    for fpi, fpart in enumerate(fr.get("parts", [])):
                        if "inlineData" in fpart:
                            mime = str((fpart.get("inlineData") or {}).get("mimeType", "image/png"))
                            slot_id = fr_vid if mime.startswith("video/") and fr_vid else fr_mid
                            image_slots.append((ci, pi, fpi, slot_id, mime))

        if len(image_slots) <= self.keep_recent_images:
            # Strip private helper key before sending to Vertex
            cleaned = copy.deepcopy(contents)
            for msg in cleaned:
                for p in msg.get("parts", []):
                    p.pop("_media_id", None)
            return cleaned

        drop_set = set(range(len(image_slots) - self.keep_recent_images))
        cleaned = copy.deepcopy(contents)
        # Drop from highest fpi downwards so popping indices stays valid
        for idx in range(len(image_slots) - 1, -1, -1):
            ci, pi, fpi, mid, mime = image_slots[idx]
            if idx not in drop_set:
                if fpi is None:
                    cleaned[ci]["parts"][pi].pop("_media_id", None)
                continue
            if mime.startswith("video/"):
                note = f"[Earlier video clip omitted; video_id={mid}.]" if mid else "[Earlier video clip omitted.]"
            else:
                note = (
                    f"[Earlier lossless screenshot omitted; media_id={mid}. "
                    f"Call view_image(media_id='{mid}') if you need to re-inspect it.]"
                    if mid
                    else "[Earlier screenshot omitted.]"
                )
            if fpi is None:
                cleaned[ci]["parts"][pi] = {"text": note}
            else:
                fr = cleaned[ci]["parts"][pi]["functionResponse"]
                fr_parts = fr.get("parts")
                if isinstance(fr_parts, list) and 0 <= fpi < len(fr_parts):
                    fr_parts.pop(fpi)
                if not fr_parts:
                    fr.pop("parts", None)
                resp_obj = fr.get("response")
                if isinstance(resp_obj, dict):
                    resp_obj["screenshot_note"] = note
        return cleaned

    def run_task(self, goal: str, *, max_action_steps: int = 50) -> AgentRunResult:
        t_start = time.perf_counter()
        result = AgentRunResult(finished=False, status="max_steps")

        # Initial observation so turn 1 immediately sees the starting screen!
        init_obs = self.rt.readonly.observe()
        init_payload = _strip_pixel_fields(init_obs.model_dump(exclude_none=True))
        init_mid = init_obs.screenshot_id or ""
        init_b64 = self._encode_png_b64(init_mid) if init_mid else None

        first_parts: list[dict[str, Any]] = [
            {
                "text": (
                    f"TASK GOAL:\n{goal}\n\n"
                    f"Initial observation (screenshot_id={init_mid}, "
                    f"foreground={init_payload.get('data', {}).get('foreground_package')}):"
                )
            }
        ]
        if init_b64:
            first_parts.append(
                {"inlineData": {"mimeType": "image/png", "data": init_b64}, "_media_id": init_mid}
            )
        contents: list[dict[str, Any]] = [{"role": "user", "parts": first_parts}]

        max_turns = max(max_action_steps + 25, int(max_action_steps * 1.5))
        no_tool_nudges = 0
        final_finish_turn_used = False

        for turn in range(1, max_turns + 1):
            at_step_limit = result.action_steps >= max_action_steps
            if at_step_limit and final_finish_turn_used:
                result.status = "max_steps"
                result.summary = f"Reached action step limit ({max_action_steps})."
                break

            active_tools = self._tools
            if at_step_limit:
                # Allow ONE final read-only turn solely to inspect the last screenshot and call finish_task
                final_finish_turn_used = True
                active_tools = self._finish_only_tools

            req_contents = self._prune_old_images(contents)
            resp = self.llm.generate(
                contents=req_contents,
                tools=active_tools,
                system_instruction=SYSTEM_INSTRUCTION,
            )
            result.llm_turns += 1

            llm_telemetry = {
                "llm_ms": resp.get("latency_ms", 0.0),
                "llm_req_ms": resp.get("req_ms", resp.get("latency_ms", 0.0)),
                "llm_ttfb_ms": resp.get("ttfb_ms", resp.get("req_ms", resp.get("latency_ms", 0.0))),
                "llm_attempts": resp.get("attempts", 1),
                "llm_payload_kb": resp.get("payload_kb", 0.0),
            }
            if int(resp.get("attempts", 1)) > 1:
                llm_telemetry["llm_attempt_details"] = resp.get("attempt_details")

            if not resp["ok"]:
                result.status = "error"
                result.error = resp.get("error", "Vertex API error")
                result.summary = f"LLM error at turn {turn}: {result.error}"
                result.trace.append({"turn": turn, **llm_telemetry, "error": result.error})
                break

            data = resp["data"]
            usage = data.get("usageMetadata", {})
            result.prompt_tokens += int(usage.get("promptTokenCount", 0))
            result.output_tokens += int(usage.get("candidatesTokenCount", 0))
            result.thought_tokens += int(usage.get("thoughtsTokenCount", 0))

            cands = data.get("candidates", [])
            if not cands:
                result.status = "error"
                result.error = f"Empty candidates: {str(data)[:300]}"
                result.summary = result.error
                break

            finish_reason = str(cands[0].get("finishReason") or "")
            raw_content = cands[0].get("content")
            model_content = raw_content if isinstance(raw_content, dict) else {"role": "model", "parts": []}
            model_parts = [p for p in (model_content.get("parts") or []) if isinstance(p, dict) and p]
            # Preserve exact model turn (including thoughtSignature), but never append empty `parts` (causes HTTP 400)!
            if model_parts:
                contents.append({**model_content, "role": model_content.get("role", "model"), "parts": model_parts})
            else:
                contents.append(
                    {"role": "model", "parts": [{"text": f"[Empty model response: finishReason={finish_reason or 'UNKNOWN'}]"}]}
                )

            fn_calls = [p["functionCall"] for p in model_parts if "functionCall" in p]
            text_snippets = [p.get("text", "") for p in model_parts if "text" in p and not p.get("thought")]
            thought_snippets = [p.get("text", "") for p in model_parts if p.get("thought") and "text" in p]

            if not fn_calls:
                no_tool_nudges += 1
                result.trace.append(
                    {
                        "turn": turn,
                        **llm_telemetry,
                        "finish_reason": finish_reason,
                        "text": "".join(text_snippets)[:500],
                        "nudge": no_tool_nudges,
                    }
                )
                if at_step_limit:
                    result.status = "max_steps"
                    result.summary = f"Reached action step limit ({max_action_steps}) without finish_task."
                    break
                if no_tool_nudges >= 3:
                    result.status = "error"
                    result.summary = f"Model stopped issuing tool calls ({finish_reason or 'EMPTY'})."
                    break
                if finish_reason == "RECITATION":
                    nudge_text = (
                        "Your previous response was blocked by RECITATION (verbatim copying). "
                        "Briefly paraphrase or summarize in your own words instead of quoting verbatim, "
                        "and emit one tool call now."
                    )
                elif finish_reason == "MAX_TOKENS":
                    nudge_text = (
                        "Your previous response hit MAX_TOKENS before emitting a tool call. "
                        "Keep your reasoning brief and emit one tool call now "
                        "(for very long text, split across multiple type_text calls)."
                    )
                elif not model_parts or finish_reason == "MALFORMED_FUNCTION_CALL":
                    nudge_text = (
                        f"Your previous response returned no valid tool call (finishReason={finish_reason or 'EMPTY'}). "
                        "Keep your arguments concise and valid JSON, and emit one tool call now."
                    )
                else:
                    nudge_text = (
                        "Please invoke a tool to continue executing the task, "
                        "or call finish_task(status='completed'|'infeasible', summary=..., answer=...) "
                        "if you have already visually verified completion."
                    )
                contents.append({"role": "user", "parts": [{"text": nudge_text}]})
                continue

            no_tool_nudges = 0
            response_parts: list[dict[str, Any]] = []
            finish_triggered = False

            for fc in fn_calls:
                fn_name = str(fc["name"])
                fn_args = dict(fc.get("args") or {})
                fc_id = fc.get("id")

                if fn_name == "finish_task":
                    result.finished = True
                    result.status = str(fn_args.get("status") or "completed")
                    ans = fn_args.get("answer")
                    result.answer = str(ans) if ans is not None and str(ans) != "" else None
                    result.summary = str(fn_args.get("summary") or "")
                    result.trace.append(
                        {
                            "turn": turn,
                            "action_step": result.action_steps,
                            **llm_telemetry,
                            "tool": "finish_task",
                            "args": fn_args,
                            "thought": "".join(thought_snippets)[:400],
                        }
                    )
                    finish_triggered = True
                    break

                if (at_step_limit or fn_name not in _READONLY_TOOLS) and result.action_steps >= max_action_steps:
                    tool_resp = {
                        "ok": False,
                        "status": "blocked",
                        "error": f"Action step limit ({max_action_steps}) already reached; only finish_task is permitted.",
                    }
                    media_id = None
                    tool_ms = 0.0
                else:
                    t_tool = time.perf_counter()
                    tool_resp, media_id = self._dispatch_tool(fn_name, fn_args)
                    tool_ms = round((time.perf_counter() - t_tool) * 1000.0, 1)

                    if fn_name not in _READONLY_TOOLS:
                        result.action_steps += 1

                if result.action_steps >= max_action_steps:
                    tool_resp["notice"] = (
                        "Session action limit reached. No further device actions are allowed; "
                        "inspect the final screenshot and call finish_task(...) now."
                    )

                fr_obj: dict[str, Any] = {
                    "name": fn_name,
                    "response": tool_resp,
                }
                if fc_id:
                    fr_obj["id"] = fc_id

                fr_parts: list[dict[str, Any]] = []
                vid_id = (tool_resp.get("data") or {}).get("video_id") if isinstance(tool_resp, dict) else None
                if vid_id:
                    try:
                        vb64, _ = self.rt.media.encode_video_b64(str(vid_id))
                        fr_parts.append({"inlineData": {"mimeType": "video/mp4", "data": vb64}})
                    except Exception:
                        pass
                if media_id:
                    b64 = self._encode_png_b64(media_id)
                    if b64:
                        fr_parts.append({"inlineData": {"mimeType": "image/png", "data": b64}})
                if fr_parts:
                    fr_obj["parts"] = fr_parts

                response_parts.append({"functionResponse": fr_obj})
                result.trace.append(
                    {
                        "turn": turn,
                        "action_step": result.action_steps,
                        **llm_telemetry,
                        "tool_ms": tool_ms,
                        "tool": fn_name,
                        "args": fn_args,
                        "ok": tool_resp.get("ok"),
                        "summary": str(tool_resp.get("summary", ""))[:240],
                        "screenshot_id": media_id,
                        "thought": "".join(thought_snippets)[:400],
                    }
                )

            if finish_triggered:
                break

            contents.append({"role": "user", "parts": response_parts})

        # Ensure any lingering active touch stream is released cleanly
        try:
            if self.rt.driver.active_touch() is not None:
                self.rt.driver.touch_up(cancel=True)
        except Exception:
            pass

        totals = self.rt.store.get_session_totals(self.rt.session_id)
        result.decision_calls = int(totals.get("model_calls", 0))
        result.decision_cost_usd = round(float(totals.get("cost_usd", 0.0)), 6)
        result.elapsed_s = round(time.perf_counter() - t_start, 2)
        return result
