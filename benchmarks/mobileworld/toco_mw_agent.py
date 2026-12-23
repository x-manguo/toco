"""Toco Agentic BaseAgent adapter for Tongyi-MAI/MobileWorld (`mw eval --agent-type <this_file>`).

Design:
- Zero modifications to `src/toco/` core or upstream `Tongyi-MAI/MobileWorld`.
- Inherits from `mobile_world.agents.base.MCPAgent` (via module reference so `registry.py`'s
  `load_agent_from_file` discovers ONLY `TocoMobileWorldAgent`).
- Reuses Toco's SSE streaming `VertexGemini4Client`, `DecisionKeyPoolGateway` (Decision-1),
  lossless `MediaStore` + `crop_zoom` (`coord_frame`) + `view_image`, and isolated `run_python`.
- Local read-only perception/compute tools execute inside `predict()` at 0 MobileWorld steps;
  every device/environment action maps 1:1 to MobileWorld's official `JSONAction`.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from typing import Any
import weakref

from PIL import Image

# Ensure `toco/src` and `toco` root are importable when dynamically loaded by `mw eval`
_REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_REPO_ROOT / "src"), str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from benchmarks.vertex_client import (
    AIStudioGeminiClient,
    VertexGemini4Client,
    VertexTokenManager,
    load_env_file_in_memory as _load_env_file_in_memory,
)
from toco.core.coords import norm_box_to_pixel, norm_to_pixel
from toco.core.types import A3Spec, Locator, TocoValidationError
from toco.models.gateway import DecisionClient, DecisionKeyPoolGateway, GeminiDecisionsGateway
from toco.storage.media import MediaStore
from toco.tools.actions import _compute_screen_change
from toco.tools.locate import Decision1LocatorBackend
from toco.tools.python_sandbox import execute_python_sandbox

# Import MobileWorld base via module reference so `inspect.getmembers` in `registry.py`
# does NOT accidentally pick up `MCPAgent` itself before `TocoMobileWorldAgent`!
try:
    from mobile_world.agents import base as _mw_base
    from mobile_world.runtime.utils import models as _mw_models
except ImportError:  # Allows offline unit testing without MobileWorld installed locally

    class _FallbackMCPAgent:
        def __init__(self, tools: list[dict] | None = None, *args: Any, **kwargs: Any):
            self.tools = tools or []
            self.instruction: str | None = None
            self._total_prompt_tokens = 0
            self._total_completion_tokens = 0
            self._total_cached_tokens = 0

        def initialize(self, instruction: str) -> bool:
            self.instruction = instruction
            self.initialize_hook(instruction)
            return True

        def initialize_hook(self, instruction: str) -> None:
            pass

        def done(self) -> None:
            self.instruction = None
            self.reset()

        def reset(self) -> None:
            pass

        def get_total_token_usage(self) -> dict[str, int]:
            return {
                "prompt_tokens": self._total_prompt_tokens,
                "completion_tokens": self._total_completion_tokens,
                "total_tokens": self._total_prompt_tokens + self._total_completion_tokens,
            }

    class _FallbackJSONAction:
        def __init__(self, **kwargs: Any):
            for k, v in kwargs.items():
                setattr(self, k, v)
            self._data = dict(kwargs)

        def model_dump(self, exclude_none: bool = False) -> dict[str, Any]:
            if exclude_none:
                return {k: v for k, v in self._data.items() if v is not None}
            return dict(self._data)

    class _FallbackBaseMod:
        MCPAgent = _FallbackMCPAgent

    class _FallbackModelsMod:
        JSONAction = _FallbackJSONAction

    _mw_base = _FallbackBaseMod  # type: ignore[assignment]
    _mw_models = _FallbackModelsMod  # type: ignore[assignment]


_SHARED_LOCK = threading.Lock()
_SHARED_CLIENTS: dict[tuple[str, str, str, str, str], tuple[VertexGemini4Client | AIStudioGeminiClient, DecisionClient | None]] = {}

_DEFAULT_KEYS_FILE = "/work/androidworld/.private/keys.env"

_APP_NAME_ALIASES: dict[str, str] = {
    "messages": "SMS",
    "message": "SMS",
    "messaging": "SMS",
    "sms": "SMS",
    "gmail": "Mail",
    "email": "Mail",
    "mail": "Mail",
    "files": "files",
    "file manager": "files",
    "my files": "files",
    "taodian": "淘店",
    "淘店": "淘店",
    "mattermost": "Mattermost",
    "mastodon": "Mastodon",
    "calendar": "Calendar",
    "contacts": "Contacts",
    "settings": "Settings",
    "设置": "设置",
    "clock": "Clock",
    "maps": "Maps",
    "chrome": "Chrome",
    "gallery": "Gallery",
    "camera": "Camera",
}

_ROADBOOK_ALIASES: dict[str, str] = {
    "sms": "messages",
    "message": "messages",
    "messaging": "messages",
    "gmail": "mail",
    "email": "mail",
    "file manager": "files",
    "my files": "files",
    "淘店": "taodian",
    "mall": "taodian",
    "pdf": "docreader",
    "pdf viewer": "docreader",
    "simple calendar": "calendar",
    "google maps": "maps",
    "设置": "settings",
}

MW_SYSTEM_INSTRUCTION = """You are Toco, an expert autonomous Android GUI agent operating a smartphone via pure visual perception (screenshots only, no accessibility tree).

## Coordinate System & Tool Rules
1. All coordinates use a unified normalized `[0..1000]` grid: `(0, 0)` is top-left, `(1000, 1000)` is bottom-right, `(500, 500)` is screen center.
2. Targeting & reading precision:
   - Pass normalized `(x, y)` directly when the target is visually clear; OR pass `visual_appearance` + `relative_anchor` to use the visual localization model (`Decision-1`).
   - Whenever reading dense data tables, small print/numbers in PDFs or web pages, or clicking tiny controls/dense lists, use `crop_zoom(x0, y0, x1, y1)` first to inspect clearly (and pass the returned `screenshot_id` as `coord_frame` into `tap`/`double_tap`/`long_press` with local `[0..1000]` coordinates inside that zoomed image).
3. Text input (`type_text`):
   - `type_text(text)` inserts full UTF-8 text (English, Chinese, emojis, symbols, and actual multi-line line breaks) at the cursor in the CURRENTLY FOCUSED text field without touching the system clipboard.
   - For multi-line bodies (emails, messages, notes), include real newline characters inside a single `type_text` call instead of splitting across multiple `type_text` + `press_key('enter')` steps (do NOT type a literal backslash + `n`).
   - `type_text` inserts at the cursor without auto-clearing existing text. Always make sure the target field is focused before calling `type_text`, and clear existing text first (e.g., tap its `X` clear button, close/reopen the search bar, or select-all) before typing replacement text.
4. Scrolling (`swipe`):
   - `direction` is FINGER movement direction (NOT scroll direction): `direction="up"` drags finger upward to scroll DOWN to lower content; `direction="down"` drags finger downward to scroll UP.
   - For horizontal carousels, tabs, or sliders, pass explicit `start_x, start_y, end_x, end_y` in `[0..1000]`.
5. Opening apps (`open_app`):
   - Prefer `open_app(app_name)` to launch apps (e.g. Calendar, Mail, SMS, Mattermost, Mastodon, Taodian/淘店, Maps, Chrome, Files, Gallery, Contacts, Settings, Clock, Camera) or start web searches (`open_app("Chrome")`) instead of tapping home-screen icons, desktop search widgets, or swiping the app drawer.
6. Local read-only helpers:
   - `crop_zoom(x0, y0, x1, y1, media_id=...)`: lossless HD zoom for dense tables, small text, and precise `coord_frame` targeting.
   - `view_image(media_id)`: reload any earlier lossless screenshot in full resolution.
   - `run_python(code, media_id=...)`: isolated Python sandbox for arithmetic, totals, date calculations, filtering, or sampling exact pixel colors.
   - `locate(visual_appearance, relative_anchor)`: locate a target visually without clicking it.

## Task Execution Discipline
- Read the user's goal carefully — check language and all exact details, constraints, and required formatting.
- On multi-app tasks, gather and verify ALL required source facts before switching apps; use `run_python` for sums/counts/date arithmetic whenever non-trivial.
- When the goal asks for comma-separated values without specifying spacing, use compact commas with no extra spaces.
- Call `finish_task(status="completed", summary=..., answer=...)` ONLY AFTER visually verifying that every requirement is completely satisfied. Populate `answer` ONLY when the goal explicitly asks for a text answer (preserving exact table/list entries unless asked to translate or convert, and strictly following any requested output format); leave `answer` omitted/empty on action-only tasks.
"""

def build_mw_system_instruction(*, enable_decision_locator: bool = True) -> str:
    """Return the shared MobileWorld system prompt, hiding Decision-1 / `locate` when no locator is configured."""
    if enable_decision_locator:
        return MW_SYSTEM_INSTRUCTION
    return (
        MW_SYSTEM_INSTRUCTION.replace(
            "   - Pass normalized `(x, y)` directly when the target is visually clear; OR pass `visual_appearance` + `relative_anchor` to use the visual localization model (`Decision-1`).\n",
            "   - Pass normalized `(x, y)` directly when the target is visually clear.\n",
        )
        .replace(
            "   - `locate(visual_appearance, relative_anchor)`: locate a target visually without clicking it.\n",
            "",
        )
    )


# Optional per-model guardrail overlays kept strictly separate from the shared prompt so
# flagship models receive zero redundant hints and each lightweight model gets only the
# exact quirks observed for that model family (easily removed when a model upgrades).
MODEL_PROFILES: dict[str, str] = {
    "default": "",
    "flash-lite": """
## Model-Specific Guardrails (flash-lite)
- **Input focus, placeholders & clean typing**: Faded grey hint text inside an empty input field is placeholder text, not real content — tap the field and call `type_text` directly without trying to select or delete it. Never assume a newly opened screen, dialog, or search page auto-focused an input box (confirm a visible cursor or keyboard before calling `type_text`), and never type literal `\\b` or tap individual letters on the on-screen keyboard.
- **Diagnosing no-effect taps & swipes**: If a `tap` causes no visible change, do not keep tapping the same spot or assume the button is broken — full-screen coordinate estimates often miss small or top-bar icons by a short offset, so zoom in with `crop_zoom` + `coord_frame` (or use `locate`) to verify and re-aim, or check whether an adjacent icon/control is the actual interactive target. If a `swipe` causes no visible movement, stop repeating the same gesture — either the view has reached its top/bottom boundary, the finger direction is reversed (`direction` is finger motion, not scroll direction), or the gesture started on a fixed bar/floating overlay outside the scrollable area.
- **Careful `crop_zoom` & full verification**: Before reading, counting, or transcribing small or dense text, tables, or numbers from a document, web page, or crowded list, always call `crop_zoom` on the target area first — never guess from a full-screen thumbnail or recite content from memory. Always verify full messages, labels, and units rather than relying on truncated previews.
- **Plain-text memory & direct navigation**: Because earlier screenshots are pruned after several steps and internal reasoning is not durable across turns, whenever you read important facts or progress before scrolling or switching apps, include a brief 1-line plain-text summary alongside your tool call so you do not lose track and backtrack. Switch apps directly via `open_app` without pressing `home`/`back` first.
""".strip(),
}

# Per-profile runtime helper switches: flagship ('default') stays ultra-thin with zero
# extra guardrails or visual-diff annotations; lightweight models ('flash-lite') enable
# Toco's pure-vision screen-change / consecutive-unchanged feedback to curb blind loops.
MODEL_PROFILE_FEATURES: dict[str, dict[str, bool]] = {
    "default": {"visual_feedback": False, "mandatory_roadbook": False},
    "flash-lite": {"visual_feedback": True, "mandatory_roadbook": True},
}


def resolve_model_profile(
    model_name: str,
    explicit_profile: str | None = None,
) -> tuple[str, str]:
    """Resolve model-specific guardrail overlay (`('default', '')` for flagship models)."""
    raw = (explicit_profile or os.environ.get("TOCO_MW_MODEL_PROFILE", "auto")).strip().lower()
    if raw in ("none", "off", "default", "empty", "0"):
        return "default", ""
    if raw and raw != "auto":
        if raw in MODEL_PROFILES:
            return raw, MODEL_PROFILES[raw]
        raise TocoValidationError(
            f"Unknown model profile {raw!r}. Supported: {sorted(MODEL_PROFILES)} or 'auto'/'none'."
        )
    norm_model = (model_name or "").strip().lower().removeprefix("models/")
    if "flash-lite" in norm_model or "flash_lite" in norm_model:
        return "flash-lite", MODEL_PROFILES["flash-lite"]
    return "default", ""


def _is_aistudio_target(model_name: str, llm_base_url: str) -> bool:
    base = (llm_base_url or "").strip().lower()
    if base in ("aistudio", "ai_studio", "ai-studio", "gemini", "google_ai_studio"):
        return True
    if base.startswith("https://generativelanguage.googleapis.com"):
        return True
    return (model_name or "").strip().lower().removeprefix("models/").startswith("gemma-")


def _get_shared_clients(
    *,
    model_name: str,
    llm_base_url: str = "",
    api_key: str = "empty",
    thinking_level: str = "MEDIUM",
    keys_file: str | None = None,
    shared_request_type: str | None = None,
) -> tuple[VertexGemini4Client | AIStudioGeminiClient, DecisionClient | None]:
    resolved_keys = keys_file or os.environ.get("TOCO_KEYS_FILE", _DEFAULT_KEYS_FILE)
    resolved_model = (model_name or "").strip() or os.environ.get("TOCO_MW_MODEL", "gemini-4-hydrogen")
    if resolved_model.lower() in ("default", "toco", "empty", "none"):
        resolved_model = "gemini-4-hydrogen"
    resolved_thinking = (
        os.environ.get("TOCO_MW_THINKING_LEVEL", thinking_level).strip().upper() or "MEDIUM"
    )
    use_aistudio = _is_aistudio_target(resolved_model, llm_base_url)
    key_name_env = os.environ.get("TOCO_MW_AISTUDIO_KEY_NAME", "GEMINI_DECISION_FREE_KEY").strip()
    resolved_srt = (
        shared_request_type
        if shared_request_type is not None
        else os.environ.get("TOCO_VERTEX_SHARED_REQUEST_TYPE", "")
    ).strip().lower()
    if resolved_srt in ("", "none", "standard", "default"):
        resolved_srt = ""
    temp_creds_env = os.environ.get("TEMP_VERTEX_CREDENTIALS", "").strip()
    temp_proj_env = os.environ.get("TEMP_VERTEX_PROJECT_ID", "").strip()
    temp_loc_env = os.environ.get("TEMP_VERTEX_LOCATION", "").strip()
    using_temp_vertex = bool(temp_creds_env or temp_proj_env)
    proxy_url_env = os.environ.get("TOCO_VERTEX_PROXY_URL", "").strip()
    if using_temp_vertex and not use_aistudio:
        if not (temp_creds_env and temp_proj_env):
            raise TocoValidationError(
                "Both TEMP_VERTEX_CREDENTIALS and TEMP_VERTEX_PROJECT_ID must be set together "
                "to avoid mixing temporary credentials with keys.env."
            )
        if not proxy_url_env and os.environ.get("TOCO_ALLOW_DIRECT_TEMP_VERTEX", "0") != "1":
            raise TocoValidationError(
                "TEMP_VERTEX_CREDENTIALS requires TOCO_VERTEX_PROXY_URL (e.g. http://127.0.0.1:17893) "
                "so all Vertex AI & OAuth requests are fail-closed through the dedicated proxy."
            )
    cache_key = (
        resolved_keys,
        resolved_model,
        resolved_thinking,
        (
            "aistudio:" + (llm_base_url.strip() or key_name_env)
            if use_aistudio
            else f"vertex:{resolved_srt or 'standard'}:temp={int(using_temp_vertex)}:proxy={proxy_url_env}"
        ),
        "" if (api_key or "").strip().lower() in ("", "empty", "none") else "explicit_key",
    )
    with _SHARED_LOCK:
        if cache_key in _SHARED_CLIENTS:
            return _SHARED_CLIENTS[cache_key]
        keys_path = Path(resolved_keys)
        keys = _load_env_file_in_memory(keys_path) if keys_path.is_file() else {}
        if not keys and not using_temp_vertex and not use_aistudio:
            raise FileNotFoundError(f"Keys file not found: {keys_path}")
        llm: VertexGemini4Client | AIStudioGeminiClient
        if use_aistudio:
            explicit_key = (api_key or "").strip()
            if explicit_key.lower() in ("", "empty", "none"):
                resolved_api_key = (
                    keys.get(key_name_env)
                    or keys.get("GEMINI_DECISION_FREE_KEY")
                    or keys.get("GEMINI_DECISION_PAID_KEY")
                    or ""
                )
            else:
                resolved_api_key = explicit_key
            if not resolved_api_key:
                raise TocoValidationError(
                    f"AI Studio API key not found (checked --api-key and {key_name_env} in {resolved_keys})."
                )
            base_url = (
                llm_base_url.strip()
                if llm_base_url.strip().lower().startswith("https://")
                else "https://generativelanguage.googleapis.com/v1beta"
            )
            llm = AIStudioGeminiClient(
                api_key=resolved_api_key,
                model=resolved_model,
                base_url=base_url,
                thinking_level=resolved_thinking,
                timeout_s=float(os.environ.get("TOCO_MW_TIMEOUT_S", "90.0")),
                default_max_attempts=int(os.environ.get("TOCO_MW_MAX_ATTEMPTS", "10")),
                stream=True,
            )
        else:
            if using_temp_vertex:
                vertex_creds_file = temp_creds_env
                vertex_project = temp_proj_env
                vertex_location = temp_loc_env or "global"
            else:
                vertex_creds_file = (
                    os.environ.get("TOCO_VERTEX_CREDENTIALS", "").strip()
                    or keys["GOOGLE_APPLICATION_CREDENTIALS"]
                )
                vertex_project = (
                    os.environ.get("TOCO_VERTEX_PROJECT_ID", "").strip()
                    or keys["GOOGLE_CLOUD_PROJECT"]
                )
                vertex_location = (
                    os.environ.get("TOCO_VERTEX_LOCATION", "").strip()
                    or keys.get("GOOGLE_CLOUD_LOCATION", "global")
                )
            token_mgr = VertexTokenManager(
                credentials_file=vertex_creds_file,
                proxy_url=proxy_url_env,
            )
            default_timeout = "180.0" if resolved_srt == "flex" else "90.0"
            llm = VertexGemini4Client(
                project=vertex_project,
                token_manager=token_mgr,
                model=resolved_model,
                location=vertex_location,
                thinking_level=resolved_thinking,
                timeout_s=float(os.environ.get("TOCO_MW_TIMEOUT_S", default_timeout)),
                default_max_attempts=int(os.environ.get("TOCO_MW_MAX_ATTEMPTS", "10")),
                shared_request_type=resolved_srt,
                proxy_url=proxy_url_env,
                stream=True,
            )
        decision_pool: DecisionClient | None = None
        if os.environ.get("TOCO_MW_DISABLE_DECISION_LOCATOR", "0") != "1":
            free_key = keys.get("GEMINI_DECISION_FREE_KEY")
            paid_key = keys.get("GEMINI_DECISION_PAID_KEY")
            if free_key and paid_key:
                primary_gw = GeminiDecisionsGateway(free_key, key_source="keys.env:free", max_rpm=120)
                fallback_gw = GeminiDecisionsGateway(paid_key, key_source="keys.env:paid", max_rpm=600)
                decision_pool = DecisionKeyPoolGateway(primary_gw, fallback_gw)
            elif free_key or paid_key:
                decision_pool = GeminiDecisionsGateway(free_key or paid_key, key_source="keys.env")
        _SHARED_CLIENTS[cache_key] = (llm, decision_pool)
        return llm, decision_pool


def build_mw_tool_declarations(
    *,
    enable_user_interaction: bool = False,
    mcp_tools: list[dict[str, Any]] | None = None,
    roadbook_names: list[str] | None = None,
    enable_decision_locator: bool = True,
) -> list[dict[str, Any]]:
    """Build Gemini FunctionDeclarations tailored cleanly to MobileWorld + Toco read-only helpers."""
    coord_props: dict[str, Any] = {
        "x": {"type": "NUMBER"},
        "y": {"type": "NUMBER"},
        "coord_frame": {"type": "STRING"},
    }
    tap_props = (
        {
            **coord_props,
            "visual_appearance": {"type": "STRING"},
            "relative_anchor": {"type": "STRING"},
            "click_target_hint": {"type": "STRING"},
        }
        if enable_decision_locator
        else dict(coord_props)
    )
    dt_lp_props = (
        {
            **coord_props,
            "visual_appearance": {"type": "STRING"},
            "relative_anchor": {"type": "STRING"},
        }
        if enable_decision_locator
        else dict(coord_props)
    )
    decls: list[dict[str, Any]] = [
        {
            "name": "tap",
            "description": (
                "Tap a UI element. Pass normalized (x, y) in [0..1000] (optionally with `coord_frame` "
                "set to a `crop_zoom` screenshot_id), OR pass `visual_appearance` + `relative_anchor` "
                "to locate visually via Decision-1."
                if enable_decision_locator
                else "Tap a UI element using normalized (x, y) in [0..1000] (optionally with `coord_frame` set to a `crop_zoom` screenshot_id)."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": tap_props,
                **({} if enable_decision_locator else {"required": ["x", "y"]}),
            },
        },
        {
            "name": "double_tap",
            "description": (
                "Double-tap a UI element using normalized (x, y) [0..1000] (optional coord_frame) or visual_appearance+relative_anchor."
                if enable_decision_locator
                else "Double-tap a UI element using normalized (x, y) in [0..1000] (optional coord_frame)."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": dt_lp_props,
                **({} if enable_decision_locator else {"required": ["x", "y"]}),
            },
        },
        {
            "name": "long_press",
            "description": (
                "Long-press (~1s) a UI element for context menus or multi-select using normalized (x, y) [0..1000] (optional coord_frame) or visual_appearance+relative_anchor."
                if enable_decision_locator
                else "Long-press (~1s) a UI element for context menus or multi-select using normalized (x, y) in [0..1000] (optional coord_frame)."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": dt_lp_props,
                **({} if enable_decision_locator else {"required": ["x", "y"]}),
            },
        },
        {
            "name": "swipe",
            "description": (
                "Swipe/scroll/drag the screen. `direction` is FINGER movement direction: "
                "pass direction='up' to scroll DOWN to lower content, direction='down' to scroll UP. "
                "Alternatively pass explicit normalized start_x, start_y, end_x, end_y in [0..1000] "
                "(explicit coordinates take precedence over direction)."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "direction": {"type": "STRING", "enum": ["up", "down", "left", "right"]},
                    "distance": {"type": "NUMBER", "description": "Normalized distance 0.1..0.85 (default 0.5)."},
                    "start_x": {"type": "NUMBER"},
                    "start_y": {"type": "NUMBER"},
                    "end_x": {"type": "NUMBER"},
                    "end_y": {"type": "NUMBER"},
                },
            },
        },
        {
            "name": "type_text",
            "description": (
                "Insert UTF-8 text (English, Chinese, emojis, symbols, and real multi-line line breaks) at the cursor in the "
                "CURRENTLY FOCUSED text field. For multi-line bodies, include actual newline characters in a single call "
                "(never literal backslash+n) instead of splitting with press_key('enter'). Does NOT auto-clear existing text — "
                "focus and clear existing text first if replacing."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "text": {"type": "STRING", "description": "Exact text to insert (supports actual multi-line newlines)."},
                },
                "required": ["text"],
            },
        },
        {
            "name": "press_key",
            "description": "Press a system/keyboard key: 'back', 'home', or 'enter'.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "key": {"type": "STRING", "enum": ["back", "home", "enter"]},
                },
                "required": ["key"],
            },
        },
        {
            "name": "open_app",
            "description": (
                "Directly launch an installed app by name (e.g. Calendar, Mail, SMS, Mattermost, "
                "Mastodon, Taodian/淘店, Maps, Chrome, Files, Gallery, Contacts, Settings, Clock, Camera). "
                "Prefer this over tapping home-screen icons or search widgets."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "app_name": {"type": "STRING"},
                },
                "required": ["app_name"],
            },
        },
        {
            "name": "wait",
            "description": "Wait 1 second for loading/animations and observe the updated screenshot.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "crop_zoom",
            "description": (
                "Read-only: crop and upscale normalized [x0, y0, x1, y1] (0..1000) from the latest or specified media_id "
                "(supports chained zooms). Use whenever reading dense data tables, small print/numbers in PDFs or web pages, "
                "or clicking tiny controls and dense lists so you never guess from a full-screen thumbnail. "
                "Pass returned screenshot_id as `coord_frame` into tap/double_tap/long_press to click in zoomed [0..1000] space."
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
            "description": "Read-only: reload any earlier screenshot by media_id in lossless full resolution.",
            "parameters": {
                "type": "OBJECT",
                "properties": {"media_id": {"type": "STRING"}},
                "required": ["media_id"],
            },
        },
        {
            "name": "run_python",
            "description": (
                "Read-only: pure in-memory host Python sandbox ONLY (NO phone filesystem, open(), os, subprocess, "
                "or shell access; host wall clock disabled — infer dates from the device screen). "
                "Preloaded: lossless PIL `img` (plus `Image`, `ImageDraw`, `ImageStat`, `ImageChops`, `ImageFilter`, `ImageOps`), "
                "`np`, `math`, `statistics`, `Decimal`, `datetime`, `calendar`, `re`, `json`, `collections`, `itertools`, "
                "`colorsys`, and `[0..1000]` helpers (`norm_to_px`, `px_to_norm`, `crop_norm`, `sample_rgb`, `sample_hex`, `rgb_distance`). "
                "Use `print(...)` or assign `result = ...` to inspect output (optionally assign a PIL Image to `out_img` to return a visual image)."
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
        *(
            [
                {
                    "name": "locate",
                    "description": "Read-only: visually locate a UI element via Decision-1 without clicking it.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "visual_appearance": {"type": "STRING"},
                            "relative_anchor": {"type": "STRING"},
                            "click_target_hint": {"type": "STRING"},
                        },
                        "required": ["visual_appearance", "relative_anchor"],
                    },
                }
            ]
            if enable_decision_locator
            else []
        ),
        {
            "name": "finish_task",
            "description": (
                "Terminate the task after visually verifying completion. ONLY populate `answer` when the goal "
                "explicitly asks a question requiring a verbal/text answer; leave `answer` omitted/empty on action-only tasks."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "status": {"type": "STRING", "enum": ["completed", "infeasible"]},
                    "answer": {
                        "type": "STRING",
                        "description": "ONLY for question-answering tasks: exact concise answer text. Omit on action-only tasks.",
                    },
                    "summary": {"type": "STRING"},
                },
                "required": ["status", "summary"],
            },
        },
    ]

    if roadbook_names:
        rb_list_str = ", ".join(roadbook_names)
        decls.append(
            {
                "name": "read_roadbook",
                "description": (
                    "Read-only (0 env steps): read a concise single-file fat-tree UI roadbook for a specific app "
                    "(page hierarchy, icon-only/ambiguous buttons, and observed UI quirks). Omit `name` to list "
                    f"available roadbooks. Available: {rb_list_str}."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "name": {
                            "type": "STRING",
                            "description": f"App roadbook name (one of: {rb_list_str}). Omit to list all.",
                        }
                    },
                },
            }
        )

    if enable_user_interaction:
        decls.append(
            {
                "name": "ask_user",
                "description": (
                    "Ask the user a concise clarifying question when essential user-specific information is "
                    "genuinely missing and cannot be found on the device."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "question": {"type": "STRING", "description": "Clear, specific question to ask the user."},
                    },
                    "required": ["question"],
                },
            }
        )

    if mcp_tools:
        tool_summaries = []
        for t in mcp_tools:
            if isinstance(t, dict):
                fn = t.get("function", t)
                tname = fn.get("name", "")
                tdesc = str(fn.get("description", ""))[:160]
                tparams = json.dumps(fn.get("parameters", fn.get("inputSchema", {})), ensure_ascii=False)[:320]
                tool_summaries.append(f"- {tname}: {tdesc} | schema={tparams}")
        catalog = "\n".join(tool_summaries[:40])
        decls.append(
            {
                "name": "mcp_call",
                "description": f"Invoke an available external MCP tool.\nAvailable MCP tools:\n{catalog}",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "tool_name": {"type": "STRING", "description": "Exact MCP tool name from the list above."},
                        "arguments_json": {
                            "type": "STRING",
                            "description": "JSON object string of arguments matching the tool schema.",
                        },
                    },
                    "required": ["tool_name", "arguments_json"],
                },
            }
        )

    return [{"functionDeclarations": decls}]


_LOCAL_READONLY_TOOLS = frozenset({"crop_zoom", "view_image", "run_python", "locate", "read_roadbook"})


class TocoMobileWorldAgent(_mw_base.MCPAgent):
    """Toco pure-vision Agentic adapter plugging into MobileWorld's official `mw eval` runner."""

    def __init__(
        self,
        model_name: str = "gemini-4-hydrogen",
        llm_base_url: str = "",
        api_key: str = "empty",
        tools: list[dict[str, Any]] | None = None,
        *,
        env: Any | None = None,
        keep_recent_images: int = 6,
        thinking_level: str = "MEDIUM",
        keys_file: str | None = None,
        enable_user_interaction: bool | None = None,
        model_profile: str | None = None,
        enable_visual_feedback: bool | None = None,
        roadbook_dir: str | Path | None = None,
        llm_client: VertexGemini4Client | AIStudioGeminiClient | None = None,
        decision_client: DecisionClient | None = None,
        **kwargs: Any,
    ):
        resolved_tools = tools if tools is not None else (getattr(env, "tools", None) or [])
        super().__init__(tools=list(resolved_tools))
        self.model_name = model_name
        self.llm_base_url = llm_base_url
        self.api_key = api_key
        self._model_profile_name, profile_overlay = resolve_model_profile(
            model_name, explicit_profile=model_profile
        )
        profile_features = MODEL_PROFILE_FEATURES.get(self._model_profile_name, {})
        env_vf = os.environ.get("TOCO_MW_VISUAL_FEEDBACK", "").strip().lower()
        if enable_visual_feedback is not None:
            self._enable_visual_feedback = bool(enable_visual_feedback)
        elif env_vf in ("1", "true", "yes", "on"):
            self._enable_visual_feedback = True
        elif env_vf in ("0", "false", "no", "off"):
            self._enable_visual_feedback = False
        else:
            self._enable_visual_feedback = bool(profile_features.get("visual_feedback", False))
        raw_rb_dir = (
            str(roadbook_dir).strip()
            if roadbook_dir is not None
            else os.environ.get("TOCO_MW_ROADBOOK_DIR", "").strip()
        )
        self._roadbook_dir: Path | None = Path(raw_rb_dir).expanduser().resolve() if raw_rb_dir else None
        self._roadbook_names: list[str] = (
            sorted(p.stem for p in self._roadbook_dir.glob("*.md") if not p.name.startswith("."))
            if self._roadbook_dir is not None and self._roadbook_dir.is_dir()
            else []
        )
        self._enable_user_interaction = (
            bool(enable_user_interaction)
            if enable_user_interaction is not None
            else os.environ.get("TOCO_MW_ENABLE_USER_INTERACTION", "0") == "1"
        )
        env_keep = os.environ.get("TOCO_MW_KEEP_RECENT_IMAGES", "").strip()
        self.keep_recent_images = max(2, int(env_keep) if env_keep else int(keep_recent_images))

        if llm_client is not None:
            self._llm = llm_client
            self._decision_client = decision_client
        else:
            self._llm, self._decision_client = _get_shared_clients(
                model_name=model_name,
                llm_base_url=llm_base_url,
                api_key=api_key,
                thinking_level=thinking_level,
                keys_file=keys_file,
            )

        self._locator = (
            Decision1LocatorBackend(self._decision_client)
            if self._decision_client is not None
            else None
        )
        base_sys = build_mw_system_instruction(enable_decision_locator=self._locator is not None)
        sys_blocks = [base_sys.rstrip()]
        if self._enable_user_interaction:
            sys_blocks.append(
                "- If `ask_user` is available and essential user-specific information is genuinely missing and "
                "cannot be found in any app on the device, ask one concise, specific question via `ask_user`."
            )
        if self.tools:
            sys_blocks.append(
                "- If external MCP tools (`mcp_call`) are available and relevant, combine them cleanly with GUI steps."
            )
        if profile_overlay:
            sys_blocks.append(profile_overlay)
        if self._roadbook_names:
            rb_csv = ", ".join(self._roadbook_names)
            if profile_features.get("mandatory_roadbook", False):
                sys_blocks.append(
                    "## App Roadbooks (Read-Only, 0 Steps — MANDATORY)\n"
                    f"- Available fat-tree UI roadbooks: `{rb_csv}`.\n"
                    "- **MANDATORY RULE**: Before interacting with ANY app in the list above for the first time in this task "
                    "(before your first `open_app`, tap, swipe, or text input inside that app), you MUST call "
                    "`read_roadbook(name=...)` for that app first — even if the app looks simple or familiar.\n"
                    "- Only read roadbooks for the specific app(s) you are about to use (never preload unrelated apps), "
                    "and follow any UI quirks/warnings noted while always trusting the live screenshot if anything differs."
                )
            else:
                sys_blocks.append(
                    "## App Roadbooks (Read-Only, 0 Steps)\n"
                    f"- Available fat-tree UI roadbooks: `{rb_csv}`.\n"
                    "- Before navigating a multi-tab/unfamiliar app (or when looking for a non-obvious icon/menu), "
                    "call `read_roadbook(name=...)` on demand for that specific app only (never preload unrelated apps). "
                    "Always trust the live screenshot if anything differs."
                )
        self._system_instruction = (
            "\n\n".join(sys_blocks) + "\n" if len(sys_blocks) > 1 else base_sys
        )
        self._tmp_dir: Path | None = None
        self._tmp_finalizer: weakref.finalize | None = None
        self._media: MediaStore | None = None
        self._contents: list[dict[str, Any]] = []
        self._step_idx: int = 0
        self._latest_media_id: str | None = None
        self._latest_image: Image.Image | None = None
        self._pending_fcs: list[dict[str, Any]] = []
        self._buffered_ask_resp: Any = None
        self._buffered_mcp_resp: Any = None
        self._unchanged_streak: int = 0
        self._vertex_tools: list[dict[str, Any]] = []

    def _ensure_media(self) -> MediaStore:
        if self._media is None:
            self._tmp_dir = Path(tempfile.mkdtemp(prefix="toco_mw_media_"))
            self._tmp_finalizer = weakref.finalize(self, shutil.rmtree, str(self._tmp_dir), True)
            self._media = MediaStore(self._tmp_dir)
        return self._media

    def initialize_hook(self, instruction: str) -> None:
        self.reset()
        self.instruction = instruction
        self._ensure_media()
        self._vertex_tools = build_mw_tool_declarations(
            enable_user_interaction=self._enable_user_interaction,
            mcp_tools=self.tools if self.tools else None,
            roadbook_names=self._roadbook_names or None,
            enable_decision_locator=self._locator is not None,
        )

    def reset(self) -> None:
        self._contents = []
        self._step_idx = 0
        self._latest_media_id = None
        self._latest_image = None
        self._pending_fcs = []
        self._buffered_ask_resp = None
        self._buffered_mcp_resp = None
        self._unchanged_streak = 0
        self._media = None
        if self._tmp_finalizer is not None:
            self._tmp_finalizer.detach()
            self._tmp_finalizer = None
        if self._tmp_dir is not None and self._tmp_dir.exists():
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
        self._tmp_dir = None

    def _encode_png_b64(self, media_id: str) -> str:
        media = self._ensure_media()
        b64, _ = media.encode_for_mcp(media_id, max_edge=0, fmt="png", max_bytes=0)
        return b64

    def _prune_old_images(self, contents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        env_slots: list[tuple[int, int, int | None, str]] = []
        readonly_slots: list[tuple[int, int, int | None, str]] = []
        for ci, msg in enumerate(contents):
            for pi, part in enumerate(msg.get("parts", [])):
                if "inlineData" in part:
                    env_slots.append((ci, pi, None, str(part.get("_media_id", ""))))
                elif "functionResponse" in part:
                    fr = part["functionResponse"]
                    fr_name = str(fr.get("name") or "")
                    fr_mid = str((fr.get("response") or {}).get("screenshot_id", ""))
                    target_list = readonly_slots if fr_name in _LOCAL_READONLY_TOOLS else env_slots
                    for fpi, fpart in enumerate(fr.get("parts", [])):
                        if "inlineData" in fpart:
                            target_list.append((ci, pi, fpi, fr_mid))

        cleaned = copy.deepcopy(contents)
        drop_coords: set[tuple[int, int, int | None]] = set()
        if len(env_slots) > self.keep_recent_images:
            for ci, pi, fpi, _ in env_slots[: len(env_slots) - self.keep_recent_images]:
                drop_coords.add((ci, pi, fpi))
        keep_readonly_images = 2
        if len(readonly_slots) > keep_readonly_images:
            for ci, pi, fpi, _ in readonly_slots[: len(readonly_slots) - keep_readonly_images]:
                drop_coords.add((ci, pi, fpi))

        all_slots = sorted(
            env_slots + readonly_slots,
            key=lambda item: (item[0], item[1], -1 if item[2] is None else item[2]),
            reverse=True,
        )
        for ci, pi, fpi, mid in all_slots:
            if (ci, pi, fpi) not in drop_coords:
                if fpi is None:
                    cleaned[ci]["parts"][pi].pop("_media_id", None)
                continue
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

    def _resolve_point_px(self, args: dict[str, Any]) -> tuple[int, int, dict[str, Any]]:
        assert self._latest_image is not None
        img = self._latest_image
        media = self._ensure_media()

        va = args.get("visual_appearance")
        ra = args.get("relative_anchor")
        hint = args.get("click_target_hint")
        if va and ra:
            if self._locator is None:
                raise TocoValidationError("Decision-1 client is not configured; pass normalized (x, y) directly.")
            loc = Locator(
                kind="vision",
                a3=A3Spec(
                    visual_appearance=str(va),
                    relative_anchor=str(ra),
                    click_target_hint=str(hint) if hint else None,
                ),
            )
            res = self._locator.locate(img, loc, media=media)
            if not res.found or res.point_px is None:
                raise TocoValidationError(f"Decision-1 could not locate target: {va} ({ra})")
            return int(res.point_px[0]), int(res.point_px[1]), {
                "backend": res.backend,
                "point_norm": res.point_norm,
            }

        x = args.get("x")
        y = args.get("y")
        if x is None or y is None:
            raise TocoValidationError("Provide normalized (x, y) in [0..1000] or (visual_appearance + relative_anchor).")
        nx, ny = float(x), float(y)
        coord_frame = args.get("coord_frame")
        if coord_frame:
            cf_str = str(coord_frame).strip()
            if media.get_crop_meta(cf_str) is not None:
                full_x, full_y, meta = media.map_crop_point_to_full_norm(
                    cf_str, nx, ny, current_size=img.size
                )
                px, py = norm_to_pixel(full_x, full_y, img.size)
                return px, py, {
                    "backend": "coord_crop",
                    "coord_frame": cf_str,
                    "full_norm": [round(full_x, 1), round(full_y, 1)],
                    "zoom_depth": meta["depth"],
                }
            # Graceful fallback when a model passes an existing full-screen screenshot media_id as coord_frame
            try:
                frame_img = media.load_image(cf_str)
            except TocoValidationError:
                media.map_crop_point_to_full_norm(cf_str, nx, ny, current_size=img.size)
                raise  # pragma: no cover
            if (frame_img.size[0] > frame_img.size[1]) != (img.size[0] > img.size[1]):
                raise TocoValidationError(
                    f"coord_frame {cf_str!r} orientation mismatch with current screen."
                )
            px, py = norm_to_pixel(nx, ny, img.size)
            return px, py, {
                "backend": "coord_full_frame",
                "coord_frame": cf_str,
                "norm": [round(nx, 1), round(ny, 1)],
            }
        px, py = norm_to_pixel(nx, ny, img.size)
        return px, py, {"backend": "coord", "norm": [round(nx, 1), round(ny, 1)]}

    def _run_local_readonly(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        media = self._ensure_media()
        assert self._latest_image is not None and self._latest_media_id is not None
        try:
            if name == "crop_zoom":
                src_id = str(args.get("media_id") or self._latest_media_id)
                src_img = media.load_image(src_id)
                box_norm = [float(args["x0"]), float(args["y0"]), float(args["x1"]), float(args["y1"])]
                box_px = norm_box_to_pixel(box_norm, src_img.size)
                crop = src_img.crop(tuple(box_px))
                iw, ih = max(1, src_img.size[0]), max(1, src_img.size[1])
                actual_box_norm = [
                    (box_px[0] / float(iw)) * 1000.0,
                    (box_px[1] / float(ih)) * 1000.0,
                    (box_px[2] / float(iw)) * 1000.0,
                    (box_px[3] / float(ih)) * 1000.0,
                ]
                if max(crop.size) < 900:
                    scale = 900.0 / float(max(crop.size))
                    crop = crop.resize(
                        (max(1, round(crop.size[0] * scale)), max(1, round(crop.size[1] * scale))),
                        Image.Resampling.LANCZOS,
                    )
                crop_id, _, _ = media.save_image(crop, tag="crop_zoom")
                meta = media.register_crop(
                    crop_id,
                    source_media_id=src_id,
                    box_norm=actual_box_norm,
                    source_size=src_img.size,
                )
                return (
                    {
                        "ok": True,
                        "screenshot_id": crop_id,
                        "coord_frame_id": crop_id,
                        "full_box_norm": [round(float(v), 2) for v in meta["full_box_norm"]],
                        "zoom_depth": meta["depth"],
                        "summary": f"Cropped {box_norm} -> {crop_id} (pass coord_frame='{crop_id}' to tap in zoomed [0..1000] space).",
                    },
                    crop_id,
                )
            if name == "view_image":
                mid = str(args["media_id"])
                media.get_path(mid)
                return ({"ok": True, "screenshot_id": mid, "summary": f"Reloaded lossless screenshot {mid}."}, mid)
            if name == "run_python":
                src_id = str(args.get("media_id") or self._latest_media_id)
                src_img = media.load_image(src_id)
                sb = execute_python_sandbox(
                    str(args["code"]),
                    image=src_img,
                    timeout_s=10.0,
                    allow_host_clock=False,
                )
                out_mid: str | None = None
                if sb.out_image is not None:
                    out_mid, _, _ = media.save_image(sb.out_image, tag="py_out")
                resp = {
                    "ok": sb.ok,
                    "stdout": sb.stdout,
                    "result": sb.result,
                    "error": sb.error,
                    "screenshot_id": out_mid,
                }
                return ({k: v for k, v in resp.items() if v is not None}, out_mid)
            if name == "locate":
                px, py, info = self._resolve_point_px(args)
                iw, ih = self._latest_image.size
                nx = round(px / max(1, iw - 1) * 1000.0, 1)
                ny = round(py / max(1, ih - 1) * 1000.0, 1)
                return ({"ok": True, "point_norm": [nx, ny], **info}, None)
            if name == "read_roadbook":
                if self._roadbook_dir is None or not self._roadbook_names:
                    return ({"ok": False, "error": "Roadbooks are not enabled for this run."}, None)
                raw_name = str(args.get("name") or "").strip()
                if not raw_name:
                    return ({"ok": True, "available": list(self._roadbook_names)}, None)
                slug = raw_name.lower().removesuffix(".md").strip()
                slug = _ROADBOOK_ALIASES.get(slug, slug)
                if "/" in slug or "\\" in slug or ".." in slug or not slug:
                    return ({"ok": False, "error": f"Invalid roadbook name: {raw_name!r}"}, None)
                cand = (self._roadbook_dir / f"{slug}.md").resolve()
                if cand.parent != self._roadbook_dir.resolve() or not cand.is_file():
                    return (
                        {
                            "ok": False,
                            "error": f"Roadbook {raw_name!r} not found. Available: {self._roadbook_names}",
                        },
                        None,
                    )
                content = cand.read_text(encoding="utf-8")
                return (
                    {
                        "ok": True,
                        "name": slug,
                        "chars": len(content),
                        "content": content,
                    },
                    None,
                )
            return ({"ok": False, "error": f"Unknown local tool: {name}"}, None)
        except Exception as exc:
            return ({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, None)

    def _to_json_action(self, name: str, args: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        assert self._latest_image is not None
        JSONAction = _mw_models.JSONAction
        if name == "tap":
            px, py, info = self._resolve_point_px(args)
            return JSONAction(action_type="click", x=px, y=py), info
        if name == "double_tap":
            px, py, info = self._resolve_point_px(args)
            return JSONAction(action_type="double_tap", x=px, y=py), info
        if name == "long_press":
            px, py, info = self._resolve_point_px(args)
            return JSONAction(action_type="long_press", x=px, y=py), info
        if name == "swipe":
            has_explicit = all(args.get(k) is not None for k in ("start_x", "start_y", "end_x", "end_y"))
            if has_explicit:
                sx, sy = float(args["start_x"]), float(args["start_y"])
                ex, ey = float(args["end_x"]), float(args["end_y"])
            elif args.get("direction") is not None:
                d = str(args["direction"]).strip().lower()
                dist = max(0.1, min(0.85, float(args.get("distance", 0.5))))
                half_x = dist * 500.0
                center_y = 520.0
                half_y = min(300.0, dist * 500.0)
                presets = {
                    "up": (500.0, center_y + half_y, 500.0, center_y - half_y),
                    "down": (500.0, center_y - half_y, 500.0, center_y + half_y),
                    "left": (500.0 + half_x, 500.0, 500.0 - half_x, 500.0),
                    "right": (500.0 - half_x, 500.0, 500.0 + half_x, 500.0),
                }
                if d not in presets:
                    raise TocoValidationError(f"Unknown swipe direction: {d!r}")
                sx, sy, ex, ey = presets[d]
            else:
                raise TocoValidationError("swipe requires `direction` or (start_x, start_y, end_x, end_y).")
            p1 = norm_to_pixel(sx, sy, self._latest_image.size)
            p2 = norm_to_pixel(ex, ey, self._latest_image.size)
            return (
                JSONAction(
                    action_type="drag",
                    start_x=p1[0],
                    start_y=p1[1],
                    end_x=p2[0],
                    end_y=p2[1],
                ),
                {"start_norm": [round(sx, 1), round(sy, 1)], "end_norm": [round(ex, 1), round(ey, 1)]},
            )
        if name == "type_text":
            txt = str(args["text"])
            return JSONAction(action_type="input_text", text=txt), {"len": len(txt)}
        if name == "press_key":
            k = str(args["key"]).strip().lower()
            key_map = {"back": "navigate_back", "home": "navigate_home", "enter": "keyboard_enter"}
            if k not in key_map:
                raise TocoValidationError(f"Unsupported press_key: {k!r}")
            return JSONAction(action_type=key_map[k]), {"key": k}
        if name == "open_app":
            raw_app = str(args["app_name"]).strip()
            mapped = _APP_NAME_ALIASES.get(raw_app.lower(), raw_app)
            return JSONAction(action_type="open_app", app_name=mapped), {"app_name": mapped}
        if name == "wait":
            return JSONAction(action_type="wait"), {}
        if name == "ask_user":
            q = str(args["question"]).strip()
            return JSONAction(action_type="ask_user", text=q), {"question": q}
        if name == "mcp_call":
            tname = str(args["tool_name"]).strip()
            raw_json = args.get("arguments_json", "{}")
            parsed_args = json.loads(raw_json) if isinstance(raw_json, str) else dict(raw_json)
            return JSONAction(action_type="mcp", action_name=tname, action_json=parsed_args), {"mcp_tool": tname}
        if name == "finish_task":
            ans = args.get("answer")
            if ans is not None and str(ans).strip() != "":
                return JSONAction(action_type="answer", text=str(ans).strip()), {
                    "status": args.get("status"),
                    "summary": args.get("summary", ""),
                }
            return JSONAction(action_type="finished"), {
                "status": args.get("status"),
                "summary": args.get("summary", ""),
            }
        raise TocoValidationError(f"Unknown tool: {name!r}")

    def predict(self, observation: dict[str, Any]) -> tuple[str, Any]:
        """Run one MobileWorld step (allowing internal 0-step Toco read-only calls before returning JSONAction)."""
        if not self._vertex_tools:
            self._vertex_tools = build_mw_tool_declarations(
                enable_user_interaction=self._enable_user_interaction,
                mcp_tools=self.tools if self.tools else None,
                roadbook_names=self._roadbook_names or None,
                enable_decision_locator=self._locator is not None,
            )
        media = self._ensure_media()
        self._step_idx += 1

        img = observation["screenshot"]
        if not isinstance(img, Image.Image):
            raise TocoValidationError(f"Expected PIL.Image in observation['screenshot'], got {type(img)}")
        prev_img = self._latest_image
        mid, _, _ = media.save_image(img, tag=f"step_{self._step_idx:02d}")
        self._latest_media_id = mid
        self._latest_image = img
        b64_png = self._encode_png_b64(mid)

        raw_ask_resp = observation.get("ask_user_response")
        raw_mcp_resp = observation.get("tool_call")
        if raw_ask_resp is not None:
            self._buffered_ask_resp = raw_ask_resp
        if raw_mcp_resp is not None:
            self._buffered_mcp_resp = raw_mcp_resp
        ask_resp = self._buffered_ask_resp
        mcp_resp = self._buffered_mcp_resp

        prev_contents_len = len(self._contents)
        prev_pending_fcs = list(self._pending_fcs)
        prev_buffered_ask = self._buffered_ask_resp
        prev_buffered_mcp = self._buffered_mcp_resp
        prev_unchanged_streak = self._unchanged_streak

        def _rollback_turn() -> None:
            del self._contents[prev_contents_len:]
            self._pending_fcs = list(prev_pending_fcs)
            self._buffered_ask_resp = prev_buffered_ask
            self._buffered_mcp_resp = prev_buffered_mcp
            self._unchanged_streak = prev_unchanged_streak

        if not self._contents:
            # First step of the task
            first_parts: list[dict[str, Any]] = [
                {
                    "text": (
                        f"TASK GOAL:\n{self.instruction}\n\n"
                        f"Initial observation (screenshot_id={mid}):"
                    )
                },
                {"inlineData": {"mimeType": "image/png", "data": b64_png}, "_media_id": mid},
            ]
            self._contents.append({"role": "user", "parts": first_parts})
        elif self._pending_fcs:
            # Close all pending environment functionCalls 1:1 without mutating prior model parts
            primary_fc = self._pending_fcs[0]
            resp_payload: dict[str, Any] = {
                "ok": True,
                "screenshot_id": mid,
                "summary": f"Action executed; updated screenshot captured ({mid}).",
            }
            if ask_resp is not None:
                resp_payload["user_response"] = str(ask_resp)
                resp_payload["summary"] = f"User replied: {ask_resp}"
                self._buffered_ask_resp = None
                self._unchanged_streak = 0
            elif mcp_resp is not None:
                resp_payload["mcp_result"] = mcp_resp
                resp_payload["summary"] = "MCP tool returned result."
                self._buffered_mcp_resp = None
                self._unchanged_streak = 0
            elif self._enable_visual_feedback and prev_img is not None:
                delta = _compute_screen_change(prev_img, img)
                changed = bool(delta["screen_changed"])
                changed_ratio = float(delta["changed_ratio"])
                resp_payload["screen_changed"] = changed
                resp_payload["changed_ratio"] = changed_ratio
                if changed:
                    self._unchanged_streak = 0
                    resp_payload["summary"] = f"Action executed; screen changed ({mid})."
                elif primary_fc["name"] == "wait":
                    self._unchanged_streak += 1
                    resp_payload["unchanged_streak"] = self._unchanged_streak
                    resp_payload["summary"] = (
                        f"Wait completed ({mid}), screen unchanged (changed_ratio={changed_ratio:.4f})."
                    )
                elif primary_fc["name"] == "type_text" and changed_ratio < 0.002:
                    self._unchanged_streak += 1
                    resp_payload["unchanged_streak"] = self._unchanged_streak
                    resp_payload["summary"] = (
                        f"type_text executed ({mid}), with minimal overall pixel change "
                        f"(changed_ratio={changed_ratio:.4f}). Check the screenshot: if the text did not appear, "
                        "tap inside the input box to focus it before retrying."
                    )
                else:
                    self._unchanged_streak += 1
                    resp_payload["unchanged_streak"] = self._unchanged_streak
                    if self._unchanged_streak >= 2:
                        resp_payload["summary"] = (
                            f"Action executed ({mid}), but screen did NOT visibly change for "
                            f"{self._unchanged_streak} consecutive steps (changed_ratio={changed_ratio:.4f}). "
                            "Verify target coordinates/focus or switch strategy instead of repeating."
                        )
                    else:
                        resp_payload["summary"] = (
                            f"Action executed ({mid}), but screen did NOT visibly change "
                            f"(changed_ratio={changed_ratio:.4f})."
                        )

            fr_obj: dict[str, Any] = {
                "name": primary_fc["name"],
                "response": resp_payload,
                "parts": [{"inlineData": {"mimeType": "image/png", "data": b64_png}}],
            }
            if primary_fc.get("id"):
                fr_obj["id"] = primary_fc["id"]
            user_fr_parts: list[dict[str, Any]] = [{"functionResponse": fr_obj}]
            for extra_fc in self._pending_fcs[1:]:
                extra_fr: dict[str, Any] = {
                    "name": extra_fc["name"],
                    "response": {
                        "ok": False,
                        "error": "Only one device action executes per turn; this extra call was skipped.",
                    },
                }
                if extra_fc.get("id"):
                    extra_fr["id"] = extra_fc["id"]
                user_fr_parts.append({"functionResponse": extra_fr})
            self._contents.append({"role": "user", "parts": user_fr_parts})
            self._pending_fcs = []
        else:
            # Defensive fallback if prior step exited without a pending functionCall
            self._contents.append(
                {
                    "role": "user",
                    "parts": [
                        {"text": f"Updated observation (screenshot_id={mid}):"},
                        {"inlineData": {"mimeType": "image/png", "data": b64_png}, "_media_id": mid},
                    ],
                }
            )

        readonly_budget = 6
        nudges = 0
        thought_log: list[str] = []
        readonly_log: list[str] = []

        for _ in range(readonly_budget + 4):
            req_contents = self._prune_old_images(self._contents)
            resp = self._llm.generate(
                contents=req_contents,
                tools=self._vertex_tools,
                system_instruction=self._system_instruction,
            )
            if not resp.get("ok"):
                err = str(resp.get("error", "Vertex API error"))
                _rollback_turn()
                return f"[LLM ERROR] {err}", _mw_models.JSONAction(action_type="wait")

            data = resp["data"]
            usage = data.get("usageMetadata", {})
            self._total_prompt_tokens += int(usage.get("promptTokenCount", 0))
            self._total_cached_tokens += int(usage.get("cachedContentTokenCount", 0))
            self._total_completion_tokens += int(usage.get("candidatesTokenCount", 0)) + int(
                usage.get("thoughtsTokenCount", 0)
            )

            cands = data.get("candidates", [])
            if not cands:
                _rollback_turn()
                return "[EMPTY CANDIDATES]", _mw_models.JSONAction(action_type="wait")

            finish_reason = str(cands[0].get("finishReason") or "")
            raw_content = cands[0].get("content")
            model_content = raw_content if isinstance(raw_content, dict) else {"role": "model", "parts": []}
            model_parts = [p for p in (model_content.get("parts") or []) if isinstance(p, dict) and p]
            if model_parts:
                self._contents.append({**model_content, "role": model_content.get("role", "model"), "parts": model_parts})
            else:
                # Vertex AI rejects any history entry with missing/empty `parts` with HTTP 400!
                self._contents.append(
                    {"role": "model", "parts": [{"text": f"[Empty model response: finishReason={finish_reason or 'UNKNOWN'}]"}]}
                )

            fn_calls = [p["functionCall"] for p in model_parts if "functionCall" in p]
            thoughts = [p.get("text", "") for p in model_parts if p.get("thought") and "text" in p]
            texts = [p.get("text", "") for p in model_parts if "text" in p and not p.get("thought")]
            if thoughts:
                thought_log.append("".join(thoughts).strip())

            if not fn_calls:
                nudges += 1
                is_recoverable_block = (
                    finish_reason in ("MAX_TOKENS", "RECITATION", "MALFORMED_FUNCTION_CALL", "OTHER")
                    or not model_parts
                )
                if nudges >= 3:
                    # Never prematurely terminate a task on truncation/recitation/empty output — yield wait instead.
                    fallback_act = "wait" if is_recoverable_block else "finished"
                    if fallback_act == "wait":
                        _rollback_turn()
                    return "\n".join(thought_log + texts) or f"[NO TOOL CALL:{finish_reason}]", _mw_models.JSONAction(
                        action_type=fallback_act
                    )
                if finish_reason == "RECITATION":
                    nudge_text = (
                        "Your previous response was blocked by RECITATION (verbatim copying). "
                        "Paraphrase in your own words while preserving ALL exact technical terms, "
                        "entity/dataset names, dates, and numerical metrics instead of quoting verbatim, "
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
                        "Please invoke one tool to act on the device or call "
                        "finish_task(status='completed'|'infeasible', summary=..., answer=...)."
                    )
                self._contents.append({"role": "user", "parts": [{"text": nudge_text}]})
                continue

            # If the model issued multiple calls, process any leading local read-only calls first,
            # and handle the first environment-mutating action cleanly (keeping original model_parts intact!).
            fc = fn_calls[0]
            fn_name = str(fc.get("name") or "")
            raw_args = fc.get("args")
            fn_args = dict(raw_args) if isinstance(raw_args, dict) else {}

            if fn_name in _LOCAL_READONLY_TOOLS:
                if readonly_budget <= 0:
                    budget_parts: list[dict[str, Any]] = []
                    for call in fn_calls:
                        fr = {
                            "name": str(call.get("name") or ""),
                            "response": {
                                "ok": False,
                                "error": "Read-only tool budget exhausted for this step; emit one device action now.",
                            },
                        }
                        if call.get("id"):
                            fr["id"] = call["id"]
                        budget_parts.append({"functionResponse": fr})
                    self._contents.append({"role": "user", "parts": budget_parts})
                    continue
                readonly_budget -= 1
                response_parts: list[dict[str, Any]] = []
                for idx, call in enumerate(fn_calls):
                    cname = str(call.get("name") or "")
                    cargs = dict(call.get("args") or {}) if isinstance(call.get("args"), dict) else {}
                    cid = call.get("id")
                    if cname in _LOCAL_READONLY_TOOLS:
                        res_dict, out_mid = self._run_local_readonly(cname, cargs)
                        ro_tag = f"{cname}(ok={res_dict.get('ok')}"
                        if out_mid:
                            ro_tag += f",img={out_mid}"
                        elif cname == "run_python" and "result" in res_dict:
                            ro_tag += f",res={str(res_dict['result'])[:40]}"
                        elif cname == "locate" and res_dict.get("point_norm"):
                            ro_tag += f",pt={res_dict['point_norm']}"
                        elif cname == "read_roadbook" and res_dict.get("name"):
                            ro_tag += f",name={res_dict['name']}"
                        ro_tag += ")"
                        readonly_log.append(ro_tag)
                        fr = {"name": cname, "response": res_dict}
                        if cid:
                            fr["id"] = cid
                        if out_mid:
                            fr["parts"] = [
                                {"inlineData": {"mimeType": "image/png", "data": self._encode_png_b64(out_mid)}}
                            ]
                        response_parts.append({"functionResponse": fr})
                    else:
                        fr = {
                            "name": cname,
                            "response": {
                                "ok": False,
                                "error": "Device actions cannot be batched with read-only calls; issue this action next turn.",
                            },
                        }
                        if cid:
                            fr["id"] = cid
                        response_parts.append({"functionResponse": fr})
                self._contents.append({"role": "user", "parts": response_parts})
                continue

            # Environment action: translate to MobileWorld JSONAction
            try:
                action, info = self._to_json_action(fn_name, fn_args)
            except Exception as exc:
                # Feed validation error right back to the model so it can self-correct without burning a step!
                err_parts: list[dict[str, Any]] = []
                for call in fn_calls:
                    fr = {
                        "name": str(call.get("name") or ""),
                        "response": {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                    }
                    if call.get("id"):
                        fr["id"] = call["id"]
                    err_parts.append({"functionResponse": fr})
                self._contents.append({"role": "user", "parts": err_parts})
                continue

            # Record all functionCalls from this model turn so the next observation pairs 1:1
            # without ever mutating stored model_parts (preserves Thinking thoughtSignatures).
            self._pending_fcs = [
                {"name": str(call.get("name") or ""), "id": call.get("id")}
                for call in fn_calls
            ]
            thought_preview = " | ".join(t[:350] for t in thought_log if t)
            pred_lines: list[str] = []
            if thought_preview:
                pred_lines.append(f"Thought: {thought_preview}")
            if readonly_log:
                pred_lines.append(f"ReadOnly: {' ; '.join(readonly_log)}")
            pred_lines.append(f"Action: {fn_name}({json.dumps(fn_args, ensure_ascii=False)}) -> {info}")
            raw_prediction = "\n".join(pred_lines)
            return raw_prediction, action

        _rollback_turn()
        return "[READONLY BUDGET EXCEEDED]", _mw_models.JSONAction(action_type="wait")
