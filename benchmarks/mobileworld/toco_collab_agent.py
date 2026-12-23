"""Toco Big-Small Collaborative Agent for MobileWorld (`mw eval --agent-type <this_file>`).

Architecture (reuses the exact same `src/toco/core/supervision.py` core as the Antigravity Plugin):
- L2 Worker (`gemini-3.5-flash-lite` by default): handles routine low-cost GUI execution.
- 0-Token Watchdog (`SubtaskSupervisor`): masks Android status/nav bars, tracks screen changes,
  64-bit dHash page loops, periodic `checkpoint_every` check-ins, and `pre_finish_verify`.
- L3 Supervisor (`gemini-4-hydrogen` by default): sleeps at 0 token cost until woken by a
  checkpoint, anomaly escalation, or pre-finish review. Receives only the ultra-compact
  Forensic Packet (~3k tokens: 1-line/step compressed Thought-Action Ledger + 1 annotated
  6-panel red-dot/arrow collage + 1 current HD screenshot) and chooses at 0 env steps:
    1. `delegate_worker(instruction, ...)` — let worker continue or guide/reset it;
    2. `approve_finish(summary, answer)` — approve worker completion (refining answer if needed);
    3. Take over directly with device actions (`tap`/`swipe`/`type_text`/...) to fix or finish.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any
import weakref

from PIL import Image

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_REPO_ROOT / "src"), str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from benchmarks.mobileworld import toco_mw_agent as _mw
from toco.core.coords import norm_box_to_pixel, norm_to_pixel
from toco.core.supervision import (
    SubtaskSupervisor,
    compute_masked_screen_change,
    render_diagnostic_collage,
)
from toco.core.types import A3Spec, Locator, TocoValidationError
from toco.models.gateway import DecisionClient
from toco.storage.media import MediaStore
from toco.tools.locate import Decision1LocatorBackend
from toco.tools.python_sandbox import execute_python_sandbox

try:
    from mobile_world.agents import base as _mw_base
    from mobile_world.runtime.utils import models as _mw_models
except ImportError:
    _mw_base = _mw._mw_base
    _mw_models = _mw._mw_models


SUPERVISOR_SYSTEM_INSTRUCTION = """You are Toco-L3, the flagship Supervisor overseeing a fast lightweight Android GUI Worker (L2, `flash-lite`) via pure visual perception.

## Your Role & Token Efficiency
- You stay asleep at 0 token cost while L2 executes routine steps, and are woken ONLY on:
  1. `CHECKPOINT`: periodic check-in every N steps (default 9). If L2 is clearly on track with no mistakes, DO NOT micromanage — immediately call `delegate_worker(instruction="Progress looks good; continue.", checkpoint_every=9)`.
  2. `ESCALATE` (Watchdog triggered: `UNCHANGED_STREAK`, `TYPE_TEXT_NO_EFFECT`, `PAGE_LOOP`, `PAGE_OSCILLATION`, `MULTI_STEP_CYCLE`, `BLIND_SCROLL_STREAK`, or `SCROLL_OSCILLATION`): L2 is stuck or looping. Diagnose the exact cause from the compressed `StepLedger` and the incremental diagnostic collage.
  3. `PRE_FINISH_REVIEW`: L2 wants to finish the task. **Act as a strict quality gate!** Carefully verify EVERY requirement of `TASK GOAL` (exact spelling, accurate numbers/dates/units, complete untruncated content, factual confirmation of all conditions, and strict adherence to the requested output format).

## Collage-First Inspection (Lazy HD Loading)
- To cut image token costs in half, wake-up packets attach **ONLY ONE compact incremental collage** (all new steps since your last review + the current screen, up to a clean 3x3 9-panel grid with red dots/arrows and zero overlaid text). The `COLLAGE MAP` in text lists each `(row, col)` tile's exact `step` and `media_id` (plus the current `latest_media_id`).
- If the collage is sufficient to continue, guide, or approve, act immediately without loading any extra HD screenshot.
- If a specific tile is too small to read clearly, call `view_image(media_id=...)` (or `crop_zoom(..., media_id=...)` / `inspect_worker_step(step_no)`) using the exact `media_id` from `COLLAGE MAP`.
- **CRITICAL BEFORE TAKING OVER TO CLICK**: Never aim coordinates from a small collage tile! Before issuing your first coordinate-based device action (`tap`, `double_tap`, `long_press`, or explicit-coord `swipe`) after waking up with a collage, ALWAYS call `view_image(media_id='<latest_media_id>')` first (0 env steps) to load the lossless full-resolution current screen.

## Zero-Step Forensic & Control Tools
- `view_image(media_id)` / `crop_zoom(x0, y0, x1, y1, media_id=...)` / `run_python(code, media_id=...)`: standard 0-step read-only inspection & arithmetic tools.
- `inspect_worker_step(step_no, include_image=True, marked=True)`: reload any historical step's full untruncated worker thought + lossless HD frame when needed.
- `delegate_worker(instruction, checkpoint_every=9, reset_worker_context=False)`: hand control back to L2 at 0 env steps. Set `reset_worker_context=True` if L2's history is tangled in a bad loop so it starts clean with your concise instructions and the current screen.
- `approve_finish(summary, answer=...)`: ONLY during `PRE_FINISH_REVIEW` when every requirement is visually verified complete. Populate `answer` ONLY when the goal explicitly asks for a text/numeric answer (you may correct/normalize `answer` directly if you verified the true value on screen).

## Direct Takeover Rules
- If only 1–5 steps remain, or L2 is repeatedly stuck (`recommend_takeover=true`), or the remaining step needs high precision/reasoning (dense tables, counting, exact transcription, tricky UI recovery), **take over directly** (loading `view_image(latest_media_id)` first before clicking) with device actions (`tap`, `swipe`, `type_text`, `open_app`, `press_key`, `wait`, `finish_task`).
- **Surgical Takeover & Handback (Cost Discipline)**: Treat takeover as a surgical intervention rather than a permanent switch. Once you have resolved the blocker or finished the high-precision analysis/decision, if substantial routine execution remains (roughly >5 steps of standard navigation, form filling, creating items, sending messages, etc.) AND `recommend_takeover` is not set, proactively call `delegate_worker(instruction=..., checkpoint_every=9, reset_worker_context=True)` with exact concrete values and clear next steps so cheap L2 handles the remaining legwork while you return to 0-token sleep. Stay in takeover to finish directly only when <=5 steps remain, when `recommend_takeover=true`, or when the remaining steps still require continuous high-precision reasoning.
- **CRITICAL**: Whenever calling `finish_task(status="completed", summary=..., answer=...)` yourself after takeover, ALWAYS populate the `answer` parameter if `TASK GOAL` explicitly asks for a text or numeric answer (do NOT put the answer only inside `summary`!).
- All coordinates use unified `[0..1000]` normalized space; `swipe(direction='up')` scrolls DOWN; `type_text` inserts UTF-8 at cursor without auto-clearing existing text.
"""


def build_supervisor_tool_declarations(
    *,
    enable_user_interaction: bool = True,
    mcp_tools: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    base_decls = copy.deepcopy(
        _mw.build_mw_tool_declarations(
            enable_user_interaction=enable_user_interaction,
            mcp_tools=mcp_tools,
            roadbook_names=None,
        )[0]["functionDeclarations"]
    )
    extra_decls: list[dict[str, Any]] = [
        {
            "name": "inspect_worker_step",
            "description": (
                "Read-only (0 env steps): inspect a specific historical step by 1-based `step_no` to read the "
                "worker's full untruncated thought/intent, action parameters, and optionally load its lossless HD "
                "screenshot (`marked=True` shows red-dot/arrow before-frame; `marked=False` shows after-frame)."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "step_no": {"type": "INTEGER"},
                    "include_image": {"type": "BOOLEAN"},
                    "marked": {"type": "BOOLEAN"},
                },
                "required": ["step_no"],
            },
        },
        {
            "name": "delegate_worker",
            "description": (
                "Control (0 env steps): hand device execution back to the lightweight L2 worker with concise, "
                "concrete guidance for the next checkpoint window. Set `reset_worker_context=True` if the worker "
                "was confused by a prior loop so it restarts cleanly from the current screen."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "instruction": {"type": "STRING"},
                    "checkpoint_every": {"type": "INTEGER"},
                    "reset_worker_context": {"type": "BOOLEAN"},
                },
                "required": ["instruction"],
            },
        },
        {
            "name": "approve_finish",
            "description": (
                "Control (0 env steps): approve the worker's pending completion during PRE_FINISH_REVIEW and end "
                "the task immediately. Set `answer` ONLY if the task explicitly asks for a text/numeric answer."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "summary": {"type": "STRING"},
                    "answer": {"type": "STRING"},
                },
                "required": ["summary"],
            },
        },
    ]
    return [{"functionDeclarations": base_decls + extra_decls}]


_SUP_READONLY_TOOLS = frozenset({"crop_zoom", "view_image", "run_python", "locate", "inspect_worker_step"})
_WORKER_READONLY_TOOLS = frozenset({"crop_zoom", "view_image", "run_python", "locate", "read_roadbook"})


class TocoCollabMobileWorldAgent(_mw_base.MCPAgent):
    """Big-Small collaborative MobileWorld agent (`Gemini-4-Hydrogen` Supervisor + `Flash-Lite` Worker)."""

    def __init__(
        self,
        model_name: str = "gemini-3.5-flash-lite",
        llm_base_url: str = "",
        api_key: str = "empty",
        tools: list[dict[str, Any]] | None = None,
        *,
        env: Any | None = None,
        worker_model: str | None = None,
        supervisor_model: str | None = None,
        start_mode: str | None = None,
        checkpoint_every: int | None = None,
        unchanged_limit: int | None = None,
        loop_window: int | None = None,
        loop_repeat: int | None = None,
        max_handoffs: int | None = None,
        pre_finish_verify: bool | None = None,
        worker_keep_images: int = 6,
        supervisor_keep_images: int = 4,
        thinking_level: str = "MEDIUM",
        keys_file: str | None = None,
        enable_user_interaction: bool | None = None,
        roadbook_dir: str | Path | None = None,
        worker_llm_client: Any | None = None,
        supervisor_llm_client: Any | None = None,
        decision_client: DecisionClient | None = None,
        **kwargs: Any,
    ):
        resolved_tools = tools if tools is not None else (getattr(env, "tools", None) or [])
        super().__init__(tools=list(resolved_tools))

        self.worker_model = (
            (worker_model or os.environ.get("TOCO_COLLAB_WORKER_MODEL", "") or model_name).strip()
            or "gemini-3.5-flash-lite"
        )
        self.supervisor_model = (
            (supervisor_model or os.environ.get("TOCO_COLLAB_SUPERVISOR_MODEL", "")).strip()
            or "gemini-4-hydrogen"
        )
        raw_mode = (start_mode or os.environ.get("TOCO_COLLAB_START_MODE", "worker_first")).strip().lower()
        self.start_mode = "manager_first" if raw_mode == "manager_first" else "worker_first"

        self.checkpoint_every = int(
            checkpoint_every
            if checkpoint_every is not None
            else os.environ.get("TOCO_COLLAB_CHECKPOINT_EVERY", "9")
        )
        self.unchanged_limit = int(
            unchanged_limit
            if unchanged_limit is not None
            else os.environ.get("TOCO_COLLAB_UNCHANGED_LIMIT", "2")
        )
        self.loop_window = int(
            loop_window if loop_window is not None else os.environ.get("TOCO_COLLAB_LOOP_WINDOW", "12")
        )
        self.loop_repeat = int(
            loop_repeat if loop_repeat is not None else os.environ.get("TOCO_COLLAB_LOOP_REPEAT", "3")
        )
        self.max_handoffs = int(
            max_handoffs if max_handoffs is not None else os.environ.get("TOCO_COLLAB_MAX_HANDOFFS", "3")
        )
        if pre_finish_verify is not None:
            self.pre_finish_verify = bool(pre_finish_verify)
        else:
            self.pre_finish_verify = os.environ.get("TOCO_COLLAB_PRE_FINISH_VERIFY", "1") != "0"

        self.worker_keep_images = max(2, int(worker_keep_images))
        self.supervisor_keep_images = max(2, int(supervisor_keep_images))
        self._enable_user_interaction = (
            bool(enable_user_interaction)
            if enable_user_interaction is not None
            else os.environ.get("TOCO_MW_ENABLE_USER_INTERACTION", "0") == "1"
        )

        # Optional roadbooks (disabled by default per zero-prior ablation findings)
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

        _, worker_overlay = _mw.resolve_model_profile(self.worker_model)
        w_blocks = [_mw.MW_SYSTEM_INSTRUCTION.rstrip()]
        if self._enable_user_interaction:
            w_blocks.append(
                "- If `ask_user` is available and essential user-specific information is genuinely missing and "
                "cannot be found in any app on the device, ask one concise, specific question via `ask_user`."
            )
        if self.tools:
            w_blocks.append(
                "- If external MCP tools (`mcp_call`) are available and relevant, combine them cleanly with GUI steps."
            )
        if worker_overlay:
            w_blocks.append(worker_overlay)
        if self._roadbook_names:
            rb_csv = ", ".join(self._roadbook_names)
            w_blocks.append(
                f"## App Roadbooks (Read-Only, 0 Steps)\n"
                f"- Available fat-tree UI roadbooks: `{rb_csv}`.\n"
                "- Call `read_roadbook(name=...)` only when stuck on a non-obvious menu/icon."
            )
        self._worker_sys = "\n\n".join(w_blocks) + "\n"
        self._sup_sys = SUPERVISOR_SYSTEM_INSTRUCTION

        if worker_llm_client is not None:
            self._worker_llm = worker_llm_client
            self._decision_client = decision_client
        else:
            self._worker_llm, self._decision_client = _mw._get_shared_clients(
                model_name=self.worker_model,
                llm_base_url=llm_base_url,
                api_key=api_key,
                thinking_level=os.environ.get("TOCO_COLLAB_WORKER_THINKING", thinking_level),
                keys_file=keys_file,
            )

        if supervisor_llm_client is not None:
            self._sup_llm = supervisor_llm_client
        else:
            self._sup_llm, sup_dec = _mw._get_shared_clients(
                model_name=self.supervisor_model,
                llm_base_url="",
                api_key="empty",
                thinking_level=os.environ.get("TOCO_COLLAB_SUPERVISOR_THINKING", thinking_level),
                keys_file=keys_file,
            )
            if self._decision_client is None:
                self._decision_client = sup_dec

        self._locator = (
            Decision1LocatorBackend(self._decision_client)
            if self._decision_client is not None
            else None
        )

        self._tmp_dir: Path | None = None
        self._tmp_finalizer: weakref.finalize | None = None
        self._media: MediaStore | None = None
        self._supervisor: SubtaskSupervisor | None = None
        self._worker_tools: list[dict[str, Any]] = []
        self._sup_tools: list[dict[str, Any]] = []

        self._mode: str = "WORKER"
        self._step_idx: int = 0
        self._latest_media_id: str | None = None
        self._latest_image: Image.Image | None = None

        self._worker_contents: list[dict[str, Any]] = []
        self._worker_pending_fc: dict[str, Any] | None = None
        self._sup_contents: list[dict[str, Any]] = []
        self._sup_pending_fc: dict[str, Any] | None = None
        self._sup_viewed_latest_hd: bool = False
        self._in_pre_finish_review: bool = False

        # Pending device step metadata (finalized on next observation so before+after delta & dHash are exact)
        self._pending_step_meta: dict[str, Any] | None = None
        self._takeover_action_notes: list[str] = []

        # Separate token & supervision telemetry
        self.stats: dict[str, int] = {}
        self._reset_stats()

    def _reset_stats(self) -> None:
        self.stats = {
            "worker_prompt_tokens": 0,
            "worker_cached_tokens": 0,
            "worker_completion_tokens": 0,
            "worker_llm_calls": 0,
            "worker_env_steps": 0,
            "supervisor_prompt_tokens": 0,
            "supervisor_cached_tokens": 0,
            "supervisor_completion_tokens": 0,
            "supervisor_llm_calls": 0,
            "supervisor_env_steps": 0,
            "checkpoints": 0,
            "escalations": 0,
            "reviews": 0,
            "approvals": 0,
            "delegations": 0,
            "inspect_steps": 0,
        }

    def _ensure_runtime(self) -> tuple[MediaStore, SubtaskSupervisor]:
        if self._media is None:
            self._tmp_dir = Path(tempfile.mkdtemp(prefix="toco_collab_media_"))
            self._tmp_finalizer = weakref.finalize(self, shutil.rmtree, str(self._tmp_dir), True)
            self._media = MediaStore(self._tmp_dir)
            self._supervisor = SubtaskSupervisor(media=self._media, store=None)
        assert self._supervisor is not None
        return self._media, self._supervisor

    def initialize_hook(self, instruction: str) -> None:
        self.reset()
        self.instruction = instruction
        _, sup = self._ensure_runtime()
        sup.start(
            goal=instruction,
            checkpoint_every=self.checkpoint_every,
            unchanged_limit=self.unchanged_limit,
            loop_window=self.loop_window,
            loop_repeat=self.loop_repeat,
            max_handoffs=self.max_handoffs,
        )
        if self.start_mode == "manager_first":
            sup.takeover(reason="manager_first initial planning")
            self._mode = "SUPERVISOR"
        else:
            self._mode = "WORKER"

        self._worker_tools = _mw.build_mw_tool_declarations(
            enable_user_interaction=self._enable_user_interaction,
            mcp_tools=self.tools if self.tools else None,
            roadbook_names=self._roadbook_names or None,
        )
        self._sup_tools = build_supervisor_tool_declarations(
            enable_user_interaction=self._enable_user_interaction,
            mcp_tools=self.tools if self.tools else None,
        )

    def reset(self) -> None:
        self._mode = "SUPERVISOR" if self.start_mode == "manager_first" else "WORKER"
        self._step_idx = 0
        self._latest_media_id = None
        self._latest_image = None
        self._worker_contents = []
        self._worker_pending_fc = None
        self._sup_contents = []
        self._sup_pending_fc = None
        self._sup_viewed_latest_hd = False
        self._in_pre_finish_review = False
        self._pending_step_meta = None
        self._takeover_action_notes = []
        self._reset_stats()
        self._supervisor = None
        self._media = None
        if self._tmp_finalizer is not None:
            self._tmp_finalizer.detach()
            self._tmp_finalizer = None
        if self._tmp_dir is not None and self._tmp_dir.exists():
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
        self._tmp_dir = None

    def _encode_png_b64(self, media_id: str) -> str:
        media, _ = self._ensure_runtime()
        b64, _ = media.encode_for_mcp(media_id, max_edge=0, fmt="png", max_bytes=0)
        return b64

    @staticmethod
    def _prune_images(contents: list[dict[str, Any]], *, keep_env: int, keep_ro: int = 2) -> list[dict[str, Any]]:
        env_slots: list[tuple[int, int, int | None, str]] = []
        ro_slots: list[tuple[int, int, int | None, str]] = []
        ro_tools = _SUP_READONLY_TOOLS | _WORKER_READONLY_TOOLS
        for ci, msg in enumerate(contents):
            for pi, part in enumerate(msg.get("parts", [])):
                if "inlineData" in part:
                    env_slots.append((ci, pi, None, str(part.get("_media_id") or "")))
                elif "functionResponse" in part:
                    fr = part["functionResponse"]
                    fr_name = str(fr.get("name") or "")
                    fr_parts = fr.get("parts") or []
                    for fpi, fp in enumerate(fr_parts):
                        if "inlineData" in fp:
                            mid = str((fr.get("response") or {}).get("screenshot_id") or "")
                            if fr_name in ro_tools:
                                ro_slots.append((ci, pi, fpi, mid))
                            else:
                                env_slots.append((ci, pi, fpi, mid))
        keep_env_set = set(env_slots[-keep_env:])
        keep_ro_set = set(ro_slots[-keep_ro:])
        keep_set = keep_env_set | keep_ro_set
        pruned = copy.deepcopy(contents)
        for ci, msg in enumerate(pruned):
            new_parts: list[dict[str, Any]] = []
            for pi, part in enumerate(msg.get("parts", [])):
                if "inlineData" in part:
                    mid = str(part.get("_media_id") or "")
                    if (ci, pi, None, mid) in keep_set:
                        clean = {k: v for k, v in part.items() if not k.startswith("_")}
                        new_parts.append(clean)
                    else:
                        new_parts.append({"text": f"[Earlier screenshot {mid} omitted; use view_image if needed]"})
                elif "functionResponse" in part:
                    fr = part["functionResponse"]
                    fr_parts = fr.get("parts") or []
                    if fr_parts:
                        kept_fp = []
                        mid = str((fr.get("response") or {}).get("screenshot_id") or "")
                        for fpi, fp in enumerate(fr_parts):
                            if "inlineData" in fp and (ci, pi, fpi, mid) not in keep_set:
                                continue
                            kept_fp.append({k: v for k, v in fp.items() if not k.startswith("_")})
                        if kept_fp:
                            fr["parts"] = kept_fp
                        else:
                            fr.pop("parts", None)
                    new_parts.append(part)
                else:
                    new_parts.append(part)
            msg["parts"] = new_parts
        return pruned

    def _resolve_point_px(self, args: dict[str, Any]) -> tuple[int, int, dict[str, Any]]:
        assert self._latest_image is not None
        media, _ = self._ensure_runtime()
        iw, ih = self._latest_image.size
        if args.get("x") is not None and args.get("y") is not None:
            nx, ny = float(args["x"]), float(args["y"])
            cf = args.get("coord_frame")
            if cf:
                cf_str = str(cf)
                if media.get_crop_meta(cf_str) is not None:
                    full_x, full_y, meta = media.map_crop_point_to_full_norm(
                        cf_str, nx, ny, current_size=(iw, ih)
                    )
                    px, py = norm_to_pixel(full_x, full_y, (iw, ih))
                    return px, py, {"backend": "coord_frame", "coord_frame": cf_str, "norm": [round(full_x, 1), round(full_y, 1)], "depth": meta["depth"]}
                # Graceful full-frame media_id fallback
                try:
                    media.get_path(cf_str)
                    px, py = norm_to_pixel(nx, ny, (iw, ih))
                    return px, py, {"backend": "coord_full_frame", "norm": [round(nx, 1), round(ny, 1)]}
                except Exception:
                    pass
            px, py = norm_to_pixel(nx, ny, (iw, ih))
            return px, py, {"backend": "coord", "norm": [round(nx, 1), round(ny, 1)]}

        if self._locator is None:
            raise TocoValidationError("Decision-1 locator unavailable; pass normalized (x, y).")
        va = str(args.get("visual_appearance") or "").strip()
        ra = str(args.get("relative_anchor") or "").strip()
        hint = str(args.get("click_target_hint") or "").strip() or None
        if not va:
            raise TocoValidationError("Provide (x, y) or visual_appearance + relative_anchor.")
        loc = Locator(
            kind="vision",
            a3=A3Spec(visual_appearance=va, relative_anchor=ra, click_target_hint=hint) if ra else None,
            instruction=None if ra else va,
        )
        res = self._locator.locate(self._latest_image, loc, media=media)
        if not res.ok or not res.point_px or not res.point_norm:
            raise TocoValidationError(res.reason or f"Target not found: {va}")
        return int(res.point_px[0]), int(res.point_px[1]), {"backend": res.backend, "norm": res.point_norm}

    def _exec_readonly(self, name: str, args: dict[str, Any], *, allow_inspect_step: bool = False) -> tuple[dict[str, Any], str | None]:
        media, sup = self._ensure_runtime()
        assert self._latest_image is not None and self._latest_media_id is not None
        try:
            if name == "crop_zoom":
                src_id = str(args.get("media_id") or self._latest_media_id)
                src_img = media.load_image(src_id)
                box_norm = [float(args["x0"]), float(args["y0"]), float(args["x1"]), float(args["y1"])]
                box_px = norm_box_to_pixel(box_norm, src_img.size)
                crop = src_img.crop(tuple(box_px))
                iw, ih = max(1, src_img.size[0]), max(1, src_img.size[1])
                actual_box = [
                    box_px[0] / float(iw) * 1000.0,
                    box_px[1] / float(ih) * 1000.0,
                    box_px[2] / float(iw) * 1000.0,
                    box_px[3] / float(ih) * 1000.0,
                ]
                if max(crop.size) < 800:
                    sc = 800.0 / float(max(1, max(crop.size)))
                    crop = crop.resize((max(1, round(crop.size[0] * sc)), max(1, round(crop.size[1] * sc))), Image.Resampling.LANCZOS)
                cid, _, _ = media.save_image(crop, tag="crop_zoom")
                meta = media.register_crop(cid, source_media_id=src_id, box_norm=actual_box, source_size=src_img.size)
                if allow_inspect_step and src_id == self._latest_media_id:
                    self._sup_viewed_latest_hd = True
                return (
                    {
                        "ok": True,
                        "screenshot_id": cid,
                        "coord_frame_id": cid,
                        "full_box_norm": [round(float(v), 1) for v in meta["full_box_norm"]],
                    },
                    cid,
                )
            if name == "view_image":
                mid = str(args["media_id"])
                media.get_path(mid)
                if allow_inspect_step and mid == self._latest_media_id:
                    self._sup_viewed_latest_hd = True
                return ({"ok": True, "screenshot_id": mid, "summary": f"Loaded lossless image {mid}."}, mid)
            if name == "run_python":
                src_id = str(args.get("media_id") or self._latest_media_id)
                src_img = media.load_image(src_id)
                sb = execute_python_sandbox(
                    str(args["code"]),
                    image=src_img,
                    timeout_s=10.0,
                    allow_host_clock=False,
                )
                out_mid = None
                if sb.out_image is not None:
                    out_mid, _, _ = media.save_image(sb.out_image, tag="py_out")
                resp = {"ok": sb.ok, "stdout": sb.stdout, "result": sb.result, "error": sb.error, "screenshot_id": out_mid}
                return ({k: v for k, v in resp.items() if v is not None}, out_mid)
            if name == "locate":
                px, py, info = self._resolve_point_px(args)
                iw, ih = self._latest_image.size
                return ({"ok": True, "point_norm": [round(px / max(1, iw - 1) * 1000.0, 1), round(py / max(1, ih - 1) * 1000.0, 1)], **info}, None)
            if name == "read_roadbook":
                if self._roadbook_dir is None or not self._roadbook_names:
                    return ({"ok": False, "error": "Roadbooks disabled."}, None)
                raw = str(args.get("name") or "").strip().lower().removesuffix(".md")
                slug = _mw._ROADBOOK_ALIASES.get(raw, raw)
                cand = (self._roadbook_dir / f"{slug}.md").resolve()
                if cand.parent != self._roadbook_dir.resolve() or not cand.is_file():
                    return ({"ok": False, "error": f"Roadbook {raw!r} not found. Available: {self._roadbook_names}"}, None)
                return ({"ok": True, "name": slug, "content": cand.read_text(encoding="utf-8")}, None)
            if name == "inspect_worker_step" and allow_inspect_step:
                self.stats["inspect_steps"] += 1
                step_no = int(args["step_no"])
                rec = sup.get_step_detail(step_no)
                if rec is None:
                    return ({"ok": False, "error": f"Step {step_no} not found."}, None)
                marked = bool(args.get("marked", True))
                inc_img = bool(args.get("include_image", True))
                chosen_mid = (
                    (rec.marked_media_id or rec.before_media_id or rec.after_media_id)
                    if marked
                    else (rec.after_media_id or rec.before_media_id)
                )
                if inc_img and chosen_mid and chosen_mid == self._latest_media_id:
                    self._sup_viewed_latest_hd = True
                return (
                    {
                        "ok": True,
                        "step": rec.step,
                        "actor": rec.actor,
                        "tool": rec.tool,
                        "args_brief": rec.args_brief,
                        "intent": rec.intent,
                        "raw_thought": rec.raw_thought,
                        "screen_changed": rec.screen_changed,
                        "changed_ratio": rec.changed_ratio,
                        "anomaly": rec.anomaly,
                        "screenshot_id": chosen_mid if inc_img else None,
                    },
                    chosen_mid if inc_img else None,
                )
            return ({"ok": False, "error": f"Unknown read-only tool: {name}"}, None)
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
                sx, sy, ex, ey = float(args["start_x"]), float(args["start_y"]), float(args["end_x"]), float(args["end_y"])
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
                raise TocoValidationError("swipe requires direction or explicit coordinates.")
            p1 = norm_to_pixel(sx, sy, self._latest_image.size)
            p2 = norm_to_pixel(ex, ey, self._latest_image.size)
            return (
                JSONAction(action_type="drag", start_x=p1[0], start_y=p1[1], end_x=p2[0], end_y=p2[1]),
                {"start_norm": [round(sx, 1), round(sy, 1)], "end_norm": [round(ex, 1), round(ey, 1)]},
            )
        if name == "type_text":
            txt = str(args["text"])
            return JSONAction(action_type="input_text", text=txt), {"len": len(txt), "text": txt}
        if name == "press_key":
            k = str(args["key"]).strip().lower()
            key_map = {"back": "navigate_back", "home": "navigate_home", "enter": "keyboard_enter"}
            if k not in key_map:
                raise TocoValidationError(f"Unsupported press_key: {k!r}")
            return JSONAction(action_type=key_map[k]), {"key": k}
        if name == "open_app":
            raw_app = str(args["app_name"]).strip()
            mapped = _mw._APP_NAME_ALIASES.get(raw_app.lower(), raw_app)
            return JSONAction(action_type="open_app", app_name=mapped), {"app_name": mapped}
        if name == "wait":
            return JSONAction(action_type="wait"), {}
        if name == "ask_user":
            q = str(args["question"]).strip()
            return JSONAction(action_type="ask_user", text=q), {"question": q}
        if name == "mcp_call":
            tname = str(args["tool_name"]).strip()
            raw_json = args.get("arguments_json", "{}")
            parsed = json.loads(raw_json) if isinstance(raw_json, str) else dict(raw_json)
            return JSONAction(action_type="mcp", action_name=tname, action_json=parsed), {"mcp_tool": tname}
        if name == "finish_task":
            ans = args.get("answer")
            if ans is not None and str(ans).strip() != "":
                return JSONAction(action_type="answer", text=str(ans).strip()), {"summary": args.get("summary", ""), "answer": str(ans).strip()}
            return JSONAction(action_type="finished"), {"summary": args.get("summary", "")}
        raise TocoValidationError(f"Unknown tool: {name!r}")

    @staticmethod
    def _format_args_brief(name: str, args: dict[str, Any], info: dict[str, Any]) -> str:
        if name in ("tap", "double_tap", "long_press"):
            pt = info.get("norm")
            if isinstance(pt, list) and len(pt) == 2:
                return f"{pt[0]},{pt[1]}"
            return str(args.get("visual_appearance") or "")[:36]
        if name == "swipe":
            if args.get("direction"):
                return f"dir={args['direction']}"
            return f"{info.get('start_norm')}->{info.get('end_norm')}"
        if name == "type_text":
            return repr(str(args.get("text", ""))[:40])
        if name == "open_app":
            return repr(str(info.get("app_name") or args.get("app_name", "")))
        if name == "press_key":
            return str(args.get("key", ""))
        if name == "ask_user":
            return repr(str(args.get("question", ""))[:40])
        return ""

    def _call_llm(self, *, role: str) -> dict[str, Any]:
        if role == "SUPERVISOR":
            req = self._prune_images(self._sup_contents, keep_env=self.supervisor_keep_images, keep_ro=2)
            resp = self._sup_llm.generate(contents=req, tools=self._sup_tools, system_instruction=self._sup_sys)
            self.stats["supervisor_llm_calls"] += 1
        else:
            req = self._prune_images(self._worker_contents, keep_env=self.worker_keep_images, keep_ro=2)
            resp = self._worker_llm.generate(contents=req, tools=self._worker_tools, system_instruction=self._worker_sys)
            self.stats["worker_llm_calls"] += 1

        if resp.get("ok"):
            usage = (resp.get("data") or {}).get("usageMetadata", {})
            pt = int(usage.get("promptTokenCount", 0))
            cached = int(usage.get("cachedContentTokenCount", 0))
            ct = int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0))
            self._total_prompt_tokens += pt
            self._total_cached_tokens += cached
            self._total_completion_tokens += ct
            if role == "SUPERVISOR":
                self.stats["supervisor_prompt_tokens"] += pt
                self.stats["supervisor_cached_tokens"] += cached
                self.stats["supervisor_completion_tokens"] += ct
            else:
                self.stats["worker_prompt_tokens"] += pt
                self.stats["worker_cached_tokens"] += cached
                self.stats["worker_completion_tokens"] += ct
        return resp

    def _append_worker_observation(
        self,
        *,
        mid: str,
        b64_png: str,
        ask_resp: Any,
        mcp_resp: Any,
        delta: dict[str, Any] | None,
        guidance: str | None = None,
        reset_context: bool = False,
    ) -> None:
        if reset_context:
            self._worker_contents = []
            self._worker_pending_fc = None

        handover_notes = ""
        if self._takeover_action_notes:
            handover_notes = "\nSupervisor actions already executed: " + "; ".join(self._takeover_action_notes[-6:])
            self._takeover_action_notes = []

        if not self._worker_contents:
            guide_blk = f"\n\n[SUPERVISOR GUIDANCE]:\n{guidance}{handover_notes}" if (guidance or handover_notes) else ""
            self._worker_contents.append(
                {
                    "role": "user",
                    "parts": [
                        {"text": f"TASK GOAL:\n{self.instruction}{guide_blk}\n\nCurrent observation (screenshot_id={mid}):"},
                        {"inlineData": {"mimeType": "image/png", "data": b64_png}, "_media_id": mid},
                    ],
                }
            )
            return

        if self._worker_pending_fc is not None:
            resp_payload: dict[str, Any] = {"ok": True, "screenshot_id": mid}
            if ask_resp is not None:
                resp_payload["user_response"] = str(ask_resp)
                resp_payload["summary"] = f"User replied: {ask_resp}"
            elif mcp_resp is not None:
                resp_payload["mcp_result"] = mcp_resp
                resp_payload["summary"] = "MCP tool returned result."
            elif guidance is not None:
                resp_payload["supervisor_guidance"] = guidance
                if handover_notes:
                    resp_payload["supervisor_actions"] = handover_notes.strip()
                resp_payload["summary"] = f"Supervisor reviewed progress and instructed: {guidance}"
            elif delta is not None:
                changed = bool(delta.get("screen_changed", True))
                cr = float(delta.get("changed_ratio", 0.0))
                resp_payload["screen_changed"] = changed
                resp_payload["changed_ratio"] = cr
                if changed:
                    resp_payload["summary"] = f"Action executed; screen changed ({mid})."
                elif self._worker_pending_fc["name"] == "type_text" and cr < 0.002:
                    resp_payload["summary"] = (
                        f"type_text executed ({mid}), with minimal overall pixel change (changed_ratio={cr:.4f}). "
                        "Check the screenshot: if the text did not appear, tap inside the input box to focus it before retrying."
                    )
                else:
                    resp_payload["summary"] = (
                        f"Action executed ({mid}), but screen did NOT visibly change (changed_ratio={cr:.4f})."
                    )
            else:
                resp_payload["summary"] = f"Action executed; updated screenshot captured ({mid})."

            fr_obj: dict[str, Any] = {
                "name": self._worker_pending_fc["name"],
                "response": resp_payload,
                "parts": [{"inlineData": {"mimeType": "image/png", "data": b64_png}}],
            }
            if self._worker_pending_fc.get("id"):
                fr_obj["id"] = self._worker_pending_fc["id"]
            self._worker_contents.append({"role": "user", "parts": [{"functionResponse": fr_obj}]})
            self._worker_pending_fc = None
            return

        guide_txt = f"\n[SUPERVISOR GUIDANCE]: {guidance}{handover_notes}" if (guidance or handover_notes) else ""
        self._worker_contents.append(
            {
                "role": "user",
                "parts": [
                    {"text": f"Updated observation (screenshot_id={mid}):{guide_txt}"},
                    {"inlineData": {"mimeType": "image/png", "data": b64_png}, "_media_id": mid},
                ],
            }
        )

    def _wake_supervisor_with_packet(
        self,
        *,
        packet: dict[str, Any],
        latest_mid: str,
        latest_b64: str,
    ) -> None:
        collage_id = packet.get("collage_media_id")
        collage_tiles = packet.get("collage_tiles") or []
        img_parts: list[dict[str, Any]] = []
        sent_single_hd = False
        if collage_id:
            try:
                col_b64 = self._encode_png_b64(str(collage_id))
                img_parts.append({"inlineData": {"mimeType": "image/png", "data": col_b64}, "_media_id": str(collage_id)})
                sent_single_hd = (str(collage_id) == str(latest_mid)) and len(collage_tiles) <= 1
            except Exception:
                collage_id = None
        if not img_parts:
            img_parts.append({"inlineData": {"mimeType": "image/png", "data": latest_b64}, "_media_id": latest_mid})
            sent_single_hd = True
        self._sup_viewed_latest_hd = sent_single_hd

        cand_lines = []
        if packet.get("candidate_summary"):
            cand_lines.append(f"WORKER CANDIDATE SUMMARY: {packet['candidate_summary']}")
        if packet.get("candidate_answer") is not None:
            cand_lines.append(f"WORKER CANDIDATE ANSWER: {packet['candidate_answer']!r}")
        cand_blk = ("\n" + "\n".join(cand_lines)) if cand_lines else ""

        rec_takeover = " | RECOMMEND_TAKEOVER=TRUE" if packet.get("recommend_takeover") else ""
        collage_map = str(packet.get("collage_map") or "").strip()
        map_blk = f"\n\n{collage_map}" if collage_map else ""
        if collage_id and not sent_single_hd:
            img_note = (
                f"Attached image: 1 compact diagnostic collage ({collage_id}, grid={packet.get('collage_layout') or 'auto'}). "
                f"Latest full-HD screen is NOT attached by default to save tokens (latest_media_id={latest_mid}). "
                f"Call view_image(media_id='{latest_mid}') before issuing any coordinate-based takeover click, "
                "or call view_image(media_id=...) on any tile above if you need sharper details."
            )
        else:
            img_note = f"Attached image: lossless single latest screenshot ({latest_mid})."

        text_summary = (
            f"TASK GOAL:\n{self.instruction}\n\n"
            f"[SUPERVISION TRIGGER: {packet.get('trigger')} | total_steps={packet.get('total_steps')} | "
            f"handoff={packet.get('handoff_count')}/{packet.get('max_handoffs')}{rec_takeover}]"
            f"{cand_blk}\n\n"
            f"STEP LEDGER:\n{packet.get('ledger', '')}"
            f"{map_blk}\n\n"
            f"{img_note}"
        )

        if not self._sup_contents:
            self._sup_contents.append({"role": "user", "parts": [{"text": text_summary}, *img_parts]})
            return

        if self._sup_pending_fc is not None:
            resp_payload = {
                "ok": True,
                "trigger": packet.get("trigger"),
                "screenshot_id": latest_mid,
                "collage_media_id": collage_id,
                "recommend_takeover": bool(packet.get("recommend_takeover")),
                "summary": text_summary,
            }
            fr_obj: dict[str, Any] = {
                "name": self._sup_pending_fc["name"],
                "response": resp_payload,
                "parts": [{k: v for k, v in p.items() if not k.startswith("_")} for p in img_parts],
            }
            if self._sup_pending_fc.get("id"):
                fr_obj["id"] = self._sup_pending_fc["id"]
            self._sup_contents.append({"role": "user", "parts": [{"functionResponse": fr_obj}]})
            self._sup_pending_fc = None
            return

        self._sup_contents.append({"role": "user", "parts": [{"text": text_summary}, *img_parts]})

    def _append_supervisor_takeover_obs(
        self,
        *,
        mid: str,
        b64_png: str,
        ask_resp: Any,
        mcp_resp: Any,
    ) -> None:
        self._sup_viewed_latest_hd = True
        if not self._sup_contents:
            self._sup_contents.append(
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                f"TASK GOAL:\n{self.instruction}\n\n"
                                f"[MANAGER-FIRST START] Inspect the initial screen (screenshot_id={mid}). "
                                "Delegate routine execution to L2 via `delegate_worker(instruction, checkpoint_every=9)` "
                                "or act directly if the task is short/high-precision."
                            )
                        },
                        {"inlineData": {"mimeType": "image/png", "data": b64_png}, "_media_id": mid},
                    ],
                }
            )
            return
        if self._sup_pending_fc is not None:
            resp_payload: dict[str, Any] = {
                "ok": True,
                "screenshot_id": mid,
                "summary": f"Action executed; updated screenshot captured ({mid}).",
            }
            if ask_resp is not None:
                resp_payload["user_response"] = str(ask_resp)
                resp_payload["summary"] = f"User replied: {ask_resp}"
            if mcp_resp is not None:
                resp_payload["mcp_result"] = mcp_resp
                resp_payload["summary"] = "MCP tool returned result."
            fr_obj: dict[str, Any] = {
                "name": self._sup_pending_fc["name"],
                "response": resp_payload,
                "parts": [{"inlineData": {"mimeType": "image/png", "data": b64_png}}],
            }
            if self._sup_pending_fc.get("id"):
                fr_obj["id"] = self._sup_pending_fc["id"]
            self._sup_contents.append({"role": "user", "parts": [{"functionResponse": fr_obj}]})
            self._sup_pending_fc = None
            return
        self._sup_contents.append(
            {
                "role": "user",
                "parts": [
                    {"text": f"Updated observation (screenshot_id={mid}):"},
                    {"inlineData": {"mimeType": "image/png", "data": b64_png}, "_media_id": mid},
                ],
            }
        )

    def _run_role_turn(
        self,
        *,
        role: str,
        mid: str,
        b64_png: str,
    ) -> dict[str, Any]:
        """Run internal 0-step read-only loops for `WORKER` or `SUPERVISOR` until yielding a control or device call."""
        contents = self._sup_contents if role == "SUPERVISOR" else self._worker_contents
        ro_tools = _SUP_READONLY_TOOLS if role == "SUPERVISOR" else _WORKER_READONLY_TOOLS
        prev_len = len(contents)

        readonly_budget = 6
        nudges = 0
        thoughts_acc: list[str] = []
        plain_texts_acc: list[str] = []
        ro_notes: list[str] = []

        for _ in range(readonly_budget + 4):
            resp = self._call_llm(role=role)
            if not resp.get("ok"):
                del contents[prev_len:]
                return {"kind": "error", "error": str(resp.get("error", "LLM error"))}

            cands = (resp.get("data") or {}).get("candidates", [])
            if not cands:
                del contents[prev_len:]
                return {"kind": "error", "error": "EMPTY_CANDIDATES"}

            finish_reason = str(cands[0].get("finishReason") or "")
            raw_content = cands[0].get("content")
            model_content = raw_content if isinstance(raw_content, dict) else {"role": "model", "parts": []}
            model_parts = [p for p in (model_content.get("parts") or []) if isinstance(p, dict) and p]
            if model_parts:
                contents.append({**model_content, "role": model_content.get("role", "model"), "parts": model_parts})
            else:
                contents.append({"role": "model", "parts": [{"text": f"[Empty response: {finish_reason or 'UNKNOWN'}]"}]})

            fn_calls = [p["functionCall"] for p in model_parts if "functionCall" in p]
            thoughts = [p.get("text", "") for p in model_parts if p.get("thought") and "text" in p]
            plain_texts = [p.get("text", "") for p in model_parts if not p.get("thought") and "text" in p]
            if thoughts:
                thoughts_acc.append("".join(thoughts).strip())
            if plain_texts:
                pt_joined = " ".join(t.strip() for t in plain_texts if t.strip()).strip()
                if pt_joined:
                    plain_texts_acc.append(pt_joined)

            if not fn_calls:
                nudges += 1
                is_recoverable = finish_reason in ("MAX_TOKENS", "RECITATION", "MALFORMED_FUNCTION_CALL", "OTHER") or not model_parts
                if nudges >= 3:
                    if is_recoverable:
                        del contents[prev_len:]
                        return {"kind": "error", "error": f"NO_TOOL_CALL:{finish_reason}"}
                    return {"kind": "action", "name": "finish_task", "args": {"status": "completed", "summary": "Completed"}, "fc": None, "thoughts": "\n".join(thoughts_acc), "ro_notes": ro_notes}
                if finish_reason == "RECITATION":
                    nudge = (
                        "Your previous response was blocked by RECITATION (verbatim copying). "
                        "Paraphrase in your own words while preserving ALL exact technical terms, "
                        "entity/dataset names, dates, and numerical metrics instead of quoting verbatim, "
                        "and emit one tool call now."
                    )
                elif finish_reason == "MAX_TOKENS":
                    nudge = "Your previous response hit MAX_TOKENS. Keep reasoning brief and emit one tool call now."
                else:
                    nudge = "Please emit one valid tool call now."
                contents.append({"role": "user", "parts": [{"text": nudge}]})
                continue

            if all(fc.get("name") in ro_tools for fc in fn_calls):
                if readonly_budget <= 0:
                    err_parts = []
                    for fc in fn_calls:
                        fr: dict[str, Any] = {"name": str(fc.get("name") or ""), "response": {"ok": False, "error": "Read-only budget exceeded; emit a device/control action now."}}
                        if fc.get("id"):
                            fr["id"] = fc["id"]
                        err_parts.append({"functionResponse": fr})
                    contents.append({"role": "user", "parts": err_parts})
                    continue
                fr_parts = []
                for fc in fn_calls:
                    readonly_budget -= 1
                    rname = str(fc.get("name") or "")
                    rargs = dict(fc.get("args") or {})
                    rpayload, rmid = self._exec_readonly(rname, rargs, allow_inspect_step=(role == "SUPERVISOR"))
                    ro_notes.append(f"{rname}({rargs.get('step_no', '')})" if rname == "inspect_worker_step" else rname)
                    fr_obj: dict[str, Any] = {"name": rname, "response": rpayload}
                    if fc.get("id"):
                        fr_obj["id"] = fc["id"]
                    if rmid:
                        fr_obj["parts"] = [{"inlineData": {"mimeType": "image/png", "data": self._encode_png_b64(rmid)}}]
                    fr_parts.append({"functionResponse": fr_obj})
                contents.append({"role": "user", "parts": fr_parts})
                continue

            # If multiple calls include a non-read-only action, execute any read-only ones and ask model to emit
            # the device/control action cleanly as a single call (preserves 1:1 functionCall <-> functionResponse count).
            if len(fn_calls) > 1:
                fr_parts = []
                for fc in fn_calls:
                    cname = str(fc.get("name") or "")
                    cargs = dict(fc.get("args") or {})
                    if cname in ro_tools and readonly_budget > 0:
                        readonly_budget -= 1
                        rpayload, rmid = self._exec_readonly(cname, cargs, allow_inspect_step=(role == "SUPERVISOR"))
                        ro_notes.append(f"{cname}({cargs.get('step_no', '')})" if cname == "inspect_worker_step" else cname)
                        fr_obj = {"name": cname, "response": rpayload}
                        if fc.get("id"):
                            fr_obj["id"] = fc["id"]
                        if rmid:
                            fr_obj["parts"] = [{"inlineData": {"mimeType": "image/png", "data": self._encode_png_b64(rmid)}}]
                        fr_parts.append({"functionResponse": fr_obj})
                    else:
                        fr_obj = {
                            "name": cname,
                            "response": {
                                "ok": False,
                                "error": "Emit only ONE device/control action per turn (without mixing extra calls).",
                            },
                        }
                        if fc.get("id"):
                            fr_obj["id"] = fc["id"]
                        fr_parts.append({"functionResponse": fr_obj})
                contents.append({"role": "user", "parts": fr_parts})
                continue

            action_fc = fn_calls[0]
            aname = str(action_fc.get("name") or "")
            aargs = dict(action_fc.get("args") or {})
            return {
                "kind": "action",
                "name": aname,
                "args": aargs,
                "fc": action_fc,
                "thoughts": "\n".join(thoughts_acc),
                "plain_text": " | ".join(plain_texts_acc),
                "ro_notes": ro_notes,
            }

        del contents[prev_len:]
        return {"kind": "error", "error": "READONLY_LOOP_EXHAUSTED"}

    def _stats_banner(self) -> str:
        s = self.stats
        return (
            f"[COLLAB STATS] worker_steps={s['worker_env_steps']}, sup_takeover_steps={s['supervisor_env_steps']}, "
            f"sup_calls={s['supervisor_llm_calls']} (ckpt={s['checkpoints']}, esc={s['escalations']}, rev={s['reviews']}, "
            f"inspect={s['inspect_steps']}), "
            f"worker_tok={s['worker_prompt_tokens']}+{s['worker_completion_tokens']}, "
            f"sup_tok={s['supervisor_prompt_tokens']}+{s['supervisor_completion_tokens']}, "
            f"cached_tok={s['worker_cached_tokens']}/{s['supervisor_cached_tokens']}"
        )

    def predict(self, observation: dict[str, Any]) -> tuple[str, Any]:
        """Run one MobileWorld step with transparent 0-step L3 <-> L2 supervision handoffs."""
        media, sup = self._ensure_runtime()
        self._step_idx += 1

        img = observation["screenshot"]
        if not isinstance(img, Image.Image):
            raise TocoValidationError(f"Expected PIL.Image in observation['screenshot'], got {type(img)}")
        prev_img = self._latest_image
        prev_mid = self._latest_media_id
        mid, _, _ = media.save_image(img, tag=f"step_{self._step_idx:02d}")
        self._latest_media_id = mid
        self._latest_image = img
        b64_png = self._encode_png_b64(mid)

        ask_resp = observation.get("ask_user_response")
        mcp_resp = observation.get("tool_call")

        # 1. Finalize the previous device step in SubtaskSupervisor and check 0-token Watchdog
        last_delta: dict[str, Any] | None = None
        watchdog_packet: dict[str, Any] | None = None
        watchdog_kind: str | None = None
        if self._pending_step_meta is not None:
            meta = self._pending_step_meta
            self._pending_step_meta = None
            rec_res = sup.record_step(
                tool=meta["tool"],
                args_brief=meta["args_brief"],
                intent=meta.get("plain_text", ""),
                raw_thought=meta["raw_thought"],
                before_img=prev_img,
                after_img=img,
                before_media_id=prev_mid,
                after_media_id=mid,
                point_norm=meta.get("point_norm"),
                start_norm=meta.get("start_norm"),
                end_norm=meta.get("end_norm"),
                readonly_notes=meta.get("ro_notes"),
            )
            last_delta = {
                "screen_changed": rec_res.get("screen_changed", True),
                "changed_ratio": rec_res.get("changed_ratio", 0.0),
            }
            if rec_res.get("triggered"):
                watchdog_packet = rec_res.get("packet")
                watchdog_kind = str(rec_res.get("kind") or "escalate")

        trace_notes: list[str] = []

        # 2. If Watchdog fired during WORKER execution, switch immediately to SUPERVISOR (0 env steps!)
        if watchdog_packet is not None and self._mode == "WORKER":
            if watchdog_kind == "checkpoint":
                self.stats["checkpoints"] += 1
            else:
                self.stats["escalations"] += 1
            trace_notes.append(f"[SUPERVISOR WAKE: {watchdog_packet.get('trigger')}]")
            self._mode = "SUPERVISOR"
            self._in_pre_finish_review = False
            self._wake_supervisor_with_packet(packet=watchdog_packet, latest_mid=mid, latest_b64=b64_png)
        elif self._mode == "WORKER":
            self._append_worker_observation(
                mid=mid,
                b64_png=b64_png,
                ask_resp=ask_resp,
                mcp_resp=mcp_resp,
                delta=last_delta,
            )
        else:
            self._append_supervisor_takeover_obs(
                mid=mid,
                b64_png=b64_png,
                ask_resp=ask_resp,
                mcp_resp=mcp_resp,
            )

        # 3. Zero-step state-machine loop: handles WORKER <-> SUPERVISOR transitions within this single predict()
        for _handoff_hop in range(4):
            if self._mode == "WORKER":
                res = self._run_role_turn(role="WORKER", mid=mid, b64_png=b64_png)
                if res["kind"] == "error":
                    return f"[L2 ERROR] {res['error']}", _mw_models.JSONAction(action_type="wait")

                name, args, fc = res["name"], res["args"], res["fc"]
                # Intercept worker finish_task for 0-step L3 PRE_FINISH_REVIEW!
                if name == "finish_task" and self.pre_finish_verify:
                    self._worker_pending_fc = fc
                    self.stats["reviews"] += 1
                    pkt = sup.report(
                        summary=str(args.get("summary") or ""),
                        answer=str(args["answer"]).strip() if args.get("answer") is not None and str(args.get("answer")).strip() != "" else None,
                        latest_media_id=mid,
                    )
                    trace_notes.append(f"[PRE_FINISH_REVIEW: ans={pkt.get('candidate_answer')!r}]")
                    self._mode = "SUPERVISOR"
                    self._in_pre_finish_review = True
                    self._wake_supervisor_with_packet(packet=pkt, latest_mid=mid, latest_b64=b64_png)
                    continue

                # Execute worker device action
                try:
                    json_act, info = self._to_json_action(name, args)
                except Exception as exc:
                    err_fr: dict[str, Any] = {"name": name, "response": {"ok": False, "error": f"{type(exc).__name__}: {exc}"}}
                    if fc and fc.get("id"):
                        err_fr["id"] = fc["id"]
                    self._worker_contents.append({"role": "user", "parts": [{"functionResponse": err_fr}]})
                    continue

                self._worker_pending_fc = fc
                self.stats["worker_env_steps"] += 1
                args_brief = self._format_args_brief(name, args, info)
                self._pending_step_meta = {
                    "tool": name,
                    "args_brief": args_brief,
                    "plain_text": res.get("plain_text", ""),
                    "raw_thought": res["thoughts"],
                    "ro_notes": res["ro_notes"],
                    "point_norm": info.get("norm"),
                    "start_norm": info.get("start_norm"),
                    "end_norm": info.get("end_norm"),
                }
                pred_parts = [*trace_notes]
                if res["thoughts"]:
                    pred_parts.append(f"[L2 Thought]: {res['thoughts'][:600]}")
                if res["ro_notes"]:
                    pred_parts.append(f"[L2 ReadOnly]: {', '.join(res['ro_notes'])}")
                pred_parts.append(f"[L2 Action]: {name}({json.dumps(args, ensure_ascii=False)}) -> {info}")
                if name == "finish_task":
                    pred_parts.append(self._stats_banner())
                return "\n".join(pred_parts), json_act

            # SUPERVISOR mode
            res = self._run_role_turn(role="SUPERVISOR", mid=mid, b64_png=b64_png)
            if res["kind"] == "error":
                return f"[L3 ERROR] {res['error']}", _mw_models.JSONAction(action_type="wait")

            name, args, fc = res["name"], res["args"], res["fc"]

            if name == "approve_finish":
                self.stats["approvals"] += 1
                self._in_pre_finish_review = False
                st_before = sup.load_state()
                sup.finish(summary=str(args.get("summary") or ""))
                ans = args.get("answer")
                if ans is not None:
                    final_ans = str(ans).strip() if str(ans).strip() != "" else None
                else:
                    final_ans = st_before.candidate_answer
                json_act = (
                    _mw_models.JSONAction(action_type="answer", text=final_ans)
                    if final_ans is not None
                    else _mw_models.JSONAction(action_type="finished")
                )
                pred_parts = [*trace_notes]
                if res["thoughts"]:
                    pred_parts.append(f"[L3 Thought]: {res['thoughts'][:600]}")
                pred_parts.append(f"[L3 APPROVE_FINISH]: answer={final_ans!r} summary={args.get('summary', '')}")
                pred_parts.append(self._stats_banner())
                return "\n".join(pred_parts), json_act

            if name == "delegate_worker":
                self.stats["delegations"] += 1
                self._in_pre_finish_review = False
                self._sup_pending_fc = fc
                guidance = str(args.get("instruction") or "Continue executing the task.").strip()
                ckpt = int(args.get("checkpoint_every") or self.checkpoint_every)
                reset_ctx = bool(args.get("reset_worker_context", False))
                sup.resume(checkpoint_every=ckpt, handover_note=guidance)
                trace_notes.append(f"[L3 DELEGATE (reset={reset_ctx}, ckpt={ckpt})]: {guidance[:140]}")
                self._mode = "WORKER"
                self._append_worker_observation(
                    mid=mid,
                    b64_png=b64_png,
                    ask_resp=None,
                    mcp_resp=None,
                    delta=None,
                    guidance=guidance,
                    reset_context=reset_ctx,
                )
                continue

            # L3 Direct Takeover device action!
            # 0-step HD safety guard: if L3 has ONLY viewed a multi-panel collage so far and tries
            # to aim coordinates directly, deliver the single lossless HD current screen first!
            needs_hd_coords = (
                name in ("tap", "double_tap", "long_press")
                and args.get("x") is not None
                and args.get("y") is not None
                and not args.get("coord_frame")
            ) or (
                name == "swipe"
                and all(args.get(k) is not None for k in ("start_x", "start_y", "end_x", "end_y"))
            )
            if needs_hd_coords and not self._sup_viewed_latest_hd:
                self._sup_viewed_latest_hd = True
                guard_fr: dict[str, Any] = {
                    "name": name,
                    "response": {
                        "ok": False,
                        "screenshot_id": mid,
                        "error": (
                            f"You have only viewed the collage so far; inspect this single lossless HD latest "
                            f"screenshot ({mid}) and re-issue `{name}` with verified coordinates."
                        ),
                    },
                    "parts": [{"inlineData": {"mimeType": "image/png", "data": b64_png}}],
                }
                if fc and fc.get("id"):
                    guard_fr["id"] = fc["id"]
                self._sup_contents.append({"role": "user", "parts": [{"functionResponse": guard_fr}]})
                continue

            self._in_pre_finish_review = False
            if sup.load_state().status != "supervisor_takeover":
                sup.takeover(reason="L3 direct device takeover")
            try:
                json_act, info = self._to_json_action(name, args)
            except Exception as exc:
                err_fr = {"name": name, "response": {"ok": False, "error": f"{type(exc).__name__}: {exc}"}}
                if fc and fc.get("id"):
                    err_fr["id"] = fc["id"]
                self._sup_contents.append({"role": "user", "parts": [{"functionResponse": err_fr}]})
                continue

            self._sup_pending_fc = fc
            self.stats["supervisor_env_steps"] += 1
            args_brief = self._format_args_brief(name, args, info)
            self._takeover_action_notes.append(f"{name}({args_brief})")
            self._pending_step_meta = {
                "tool": name,
                "args_brief": args_brief,
                "raw_thought": res["thoughts"],
                "ro_notes": res["ro_notes"],
                "point_norm": info.get("norm"),
                "start_norm": info.get("start_norm"),
                "end_norm": info.get("end_norm"),
            }
            pred_parts = [*trace_notes]
            if res["thoughts"]:
                pred_parts.append(f"[L3 Thought]: {res['thoughts'][:600]}")
            if res["ro_notes"]:
                pred_parts.append(f"[L3 ReadOnly]: {', '.join(res['ro_notes'])}")
            pred_parts.append(f"[L3 TAKEOVER Action]: {name}({json.dumps(args, ensure_ascii=False)}) -> {info}")
            if name == "finish_task":
                sup.finish(summary=str(args.get("summary") or ""))
                pred_parts.append(self._stats_banner())
            return "\n".join(pred_parts), json_act

        return "[COLLAB HANDOFF HOP LIMIT]", _mw_models.JSONAction(action_type="wait")
