"""Out-of-process subagent transcript brief extractor for Antigravity.

Reads Antigravity's on-disk `transcript.jsonl` (and selectively `transcript_full.jsonl`
only for truncated error/supervision rows), physically strips private `thinking`
chains and noisy raw tool outputs, and emits a compact ~200-600 token briefing
for a parent L3 planner agent.

Pure Python standard library so it can run both as a fast Antigravity Hook
(`Stop` / on-demand CLI) and as a library inside Toco's MCP server.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_BRAIN_ROOT = Path.home() / ".gemini" / "antigravity" / "brain"

_SENDER_RE = re.compile(r"\bsender=([0-9a-fA-F-]{8,64})\b")
_TEST_SUMMARY_RE = re.compile(
    r"\b(\d+\s+passed(?:\s*,\s*\d+\s+(?:failed|skipped|errors?|xfailed|warnings?))*|"
    r"\d+\s+failed(?:\s*,\s*\d+\s+(?:passed|skipped|errors?))*|"
    r"Ran\s+\d+\s+tests?\s+in\s+[\d.]+s.*?(?:OK|FAILED[^\n]*))",
    re.IGNORECASE,
)
_MCP_SCHEMA_PATH_RE = re.compile(r"/mcp/[^/]+/[^/]+\.json$", re.IGNORECASE)
_IMAGE_PATH_RE = re.compile(r"\.(?:png|jpe?g|webp|gif)$", re.IGNORECASE)
_SECRET_HINT_RE = re.compile(
    r"(credentials\.json|bridge_token|\.env\.local|api[_-]?key|secret|password|token)",
    re.IGNORECASE,
)


def estimate_tokens(text: str) -> int:
    """Rough mixed CJK/ASCII token estimate (~4 ASCII chars or ~1.5 CJK chars per token)."""
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii = len(text) - ascii_chars
    return max(1, int(round(ascii_chars / 4.0 + non_ascii / 1.5)))


def _unwrap_arg_value(val: Any) -> Any:
    """Antigravity transcripts often double-encode string tool args as JSON strings."""
    if not isinstance(val, str):
        return val
    s = val.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] in "{[" and s[-1] in "}]")):
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                ds = decoded.strip()
                if len(ds) >= 2 and ds[0] in "{[" and ds[-1] in "}]":
                    try:
                        return json.loads(ds)
                    except Exception:
                        return decoded
            return decoded
        except Exception:
            if s[0] == '"' and s[-1] == '"':
                return s[1:-1]
            return val
    return val


def _unwrap_args(args: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    return {k: _unwrap_arg_value(v) for k, v in args.items()}


def _clean_one_line(text: str, limit: int = 120) -> str:
    collapsed = " ".join((text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 1)] + "…"


def _redact_if_sensitive(text: str) -> str:
    if not text:
        return text
    if _SECRET_HINT_RE.search(text) and ("=" in text or "AIza" in text or "sk-" in text):
        return "[redacted]"
    return text


def _strip_timestamp_header(content: str) -> str:
    """Strip Antigravity's leading Created At / Completed At lines from GENERIC content."""
    lines = (content or "").splitlines()
    idx = 0
    while idx < len(lines) and (
        lines[idx].startswith("Created At:") or lines[idx].startswith("Completed At:")
    ):
        idx += 1
    return "\n".join(lines[idx:]).strip()


def _parse_iso_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def _extract_mcp_fields(body: str) -> dict[str, Any]:
    """Parse JSON body (or recover head fields from a truncated MCP JSON payload)."""
    info: dict[str, Any] = {}
    if not body:
        return info
    brace = body.find("{")
    if brace < 0:
        return info
    candidate = body[brace:]
    try:
        obj = json.loads(candidate)
        if isinstance(obj, dict):
            for key in ("ok", "status", "error_code", "run_id", "tool", "summary", "error"):
                if key in obj:
                    info[key] = obj[key]
            data = obj.get("data")
            if isinstance(data, dict):
                for key in ("media_id", "screenshot_id", "collage_media_id", "latest_media_id"):
                    if data.get(key):
                        info[key] = data[key]
                sup = data.get("supervision")
                if isinstance(sup, dict):
                    if sup.get("trigger"):
                        info["trigger"] = sup["trigger"]
                    if sup.get("collage_media_id"):
                        info["collage_media_id"] = sup["collage_media_id"]
                    if sup.get("latest_media_id"):
                        info["latest_media_id"] = sup["latest_media_id"]
            return info
    except Exception:
        pass

    # Fallback regex recovery when compact transcript truncated the JSON mid-payload
    m_ok = re.search(r'"ok"\s*:\s*(true|false)', candidate)
    if m_ok:
        info["ok"] = m_ok.group(1) == "true"
    for key in (
        "status",
        "error_code",
        "run_id",
        "summary",
        "media_id",
        "collage_media_id",
        "latest_media_id",
        "trigger",
    ):
        m = re.search(rf'"{key}"\s*:\s*"((?:[^"\\]|\\.)*)"', candidate)
        if m:
            try:
                info[key] = json.loads(f'"{m.group(1)}"')
            except Exception:
                info[key] = m.group(1)
    return info


def _read_specific_jsonl_line(path: Path, line_index_0: int) -> dict[str, Any] | None:
    """Read a single 0-indexed JSONL line without loading the whole full transcript."""
    if not path.is_file() or line_index_0 < 0:
        return None
    try:
        with path.open("r", encoding="utf-8") as f:
            for idx, line in enumerate(f):
                if idx == line_index_0:
                    return json.loads(line)
    except Exception:
        return None
    return None


def _summarize_tool_args(tool_name: str, args: dict[str, Any]) -> tuple[str, str, str]:
    """Return (display_tool_name, compact_arg_summary, full_arg_summary).

    When a Toco MCP action provides `intent`, `compact_arg_summary` stays crisp
    for successful steps while `full_arg_summary` preserves `visual_appearance`
    for failed/abnormal steps so the parent can diagnose localization errors.
    """
    if tool_name == "call_mcp_tool":
        mcp_tool = str(args.get("ToolName") or "unknown")
        mcp_args = args.get("Arguments")
        if not isinstance(mcp_args, dict):
            mcp_args = {}
        display = f"mcp:{mcp_tool}"
        intent = _clean_one_line(str(mcp_args.get("intent") or ""), 36)
        detail_parts: list[str] = []
        if mcp_tool in ("tap", "double_tap", "long_press", "locate", "touch_down"):
            if mcp_args.get("ocr_text"):
                detail_parts.append(f"ocr={_clean_one_line(str(mcp_args['ocr_text']), 36)!r}")
            if mcp_args.get("visual_appearance"):
                detail_parts.append(_clean_one_line(str(mcp_args["visual_appearance"]), 48))
            elif mcp_args.get("click_target_hint"):
                detail_parts.append(_clean_one_line(str(mcp_args["click_target_hint"]), 48))
            elif "x" in mcp_args and "y" in mcp_args:
                detail_parts.append(f"({mcp_args['x']},{mcp_args['y']})")
        elif mcp_tool == "run_script":
            if mcp_args.get("summary"):
                detail_parts.append(_clean_one_line(str(mcp_args["summary"]), 48))
            if mcp_args.get("profile"):
                detail_parts.append(f"profile={mcp_args['profile']}")
            raw_code = mcp_args.get("code") or mcp_args.get("script")
            if not detail_parts and raw_code:
                first_ln = next(
                    (ln.strip() for ln in str(raw_code).splitlines() if ln.strip() and not ln.strip().startswith("#")),
                    "",
                )
                if first_ln:
                    detail_parts.append(_clean_one_line(first_ln, 48))
        elif mcp_tool == "query_roadbook":
            target = mcp_args.get("app") or mcp_args.get("goal") or mcp_args.get("query") or "catalog"
            pages = mcp_args.get("pages") or mcp_args.get("page")
            if isinstance(pages, list) and pages:
                detail_parts.append(f"{target}/{','.join(str(p) for p in pages[:2])}")
            elif pages:
                detail_parts.append(f"{target}/{pages}")
            else:
                detail_parts.append(str(target))
            if mcp_args.get("app") and mcp_args.get("goal"):
                detail_parts.append(_clean_one_line(str(mcp_args["goal"]), 32))
        elif mcp_tool == "save_app_roadbook":
            detail_parts.append(str(mcp_args.get("slug") or ""))
            pages = mcp_args.get("pages")
            if isinstance(pages, dict):
                detail_parts.append(f"pages={len(pages)}")
        elif mcp_tool == "add_user_tip":
            detail_parts.append(str(mcp_args.get("app") or ""))
            if mcp_args.get("tip"):
                detail_parts.append(_clean_one_line(str(mcp_args["tip"]), 36))
        elif mcp_tool == "move_until":
            mu_goal = mcp_args.get("goal") or mcp_args.get("aligned_condition") or mcp_args.get("condition")
            if mu_goal:
                detail_parts.append(_clean_one_line(str(mu_goal), 44))
            if mcp_args.get("axis"):
                detail_parts.append(f"axis={mcp_args['axis']}")
            adv_dir = mcp_args.get("advance_direction") or mcp_args.get("direction")
            if adv_dir:
                detail_parts.append(f"dir={adv_dir}")
        elif mcp_tool == "touch_move":
            if mcp_args.get("direction"):
                detail_parts.append(f"dir={mcp_args['direction']}")
            elif "x" in mcp_args and "y" in mcp_args:
                detail_parts.append(f"({mcp_args['x']},{mcp_args['y']})")
        elif mcp_tool == "touch_up":
            if mcp_args.get("cancel"):
                detail_parts.append("cancel=True")
        elif mcp_tool == "swipe":
            if all(k in mcp_args for k in ("start_x", "start_y", "end_x", "end_y")):
                detail_parts.append(
                    f"({mcp_args['start_x']},{mcp_args['start_y']})->({mcp_args['end_x']},{mcp_args['end_y']})"
                )
            elif mcp_args.get("direction"):
                detail_parts.append(f"dir={mcp_args['direction']}")
        elif mcp_tool == "type_text":
            txt = _redact_if_sensitive(str(mcp_args.get("text", "")))
            detail_parts.append(f"text={_clean_one_line(txt, 32)!r}")
            if mcp_args.get("method"):
                detail_parts.append(f"via={mcp_args['method']}")
        elif mcp_tool == "press_key":
            detail_parts.append(str(mcp_args.get("key") or mcp_args.get("keycode") or ""))
        elif mcp_tool == "subtask_control":
            detail_parts.append(f"action={mcp_args.get('action')}")
            if mcp_args.get("step_no") is not None:
                detail_parts.append(f"step={mcp_args['step_no']}")
        elif mcp_tool == "read_roadbook":
            detail_parts.append(str(mcp_args.get("app") or mcp_args.get("query") or "index"))
        elif mcp_tool == "run_plan":
            steps = mcp_args.get("steps")
            if isinstance(steps, list):
                detail_parts.append(f"steps={len(steps)}")
        elif mcp_tool == "need_human":
            detail_parts.append(_clean_one_line(str(mcp_args.get("reason") or ""), 40))
        else:
            for k in list(mcp_args.keys())[:2]:
                if k == "intent":
                    continue
                v = _redact_if_sensitive(str(mcp_args[k]))
                detail_parts.append(f"{k}={_clean_one_line(v, 28)}")

        detail_str = ", ".join(p for p in detail_parts if p)
        if intent:
            compact_str = intent
            if mcp_tool == "type_text" and detail_parts:
                compact_str = f"{intent} | {detail_parts[0]}"
            full_str = f"{intent} | {detail_str}" if detail_str else intent
            return display, compact_str, full_str
        return display, detail_str, detail_str

    if tool_name == "run_command":
        summary = str(args.get("toolSummary") or "").strip()
        cmd = str(args.get("CommandLine") or "").strip()
        first_line = _clean_one_line(cmd.splitlines()[0] if cmd else "", 48)
        first_line = _redact_if_sensitive(first_line)
        if summary:
            s = _clean_one_line(summary, 42)
            return tool_name, s, f"{s} | `{first_line}`" if first_line else s
        return tool_name, f"`{first_line}`", f"`{first_line}`"

    if tool_name in ("read_file", "write_file", "edit_file"):
        path_str = str(args.get("Path") or "")
        base = Path(path_str).name if path_str else ""
        if tool_name == "read_file" and (args.get("StartLine") or args.get("EndLine")):
            rng = f":{args.get('StartLine', 1)}-{args.get('EndLine', 'end')}"
            s = f"{base}{rng}"
            return tool_name, s, s
        s = base or _clean_one_line(path_str, 48)
        return tool_name, s, s

    if tool_name == "send_message":
        rec = str(args.get("Recipient") or "")[:8]
        msg = _clean_one_line(str(args.get("Message") or ""), 80)
        s = f"to={rec} «{msg}»"
        return tool_name, s, s

    if tool_name == "search_web":
        s = _clean_one_line(str(args.get("query") or ""), 50)
        return tool_name, s, s

    if tool_name == "invoke_subagent":
        s = f"{args.get('TypeName')}/{args.get('Role')}"
        return tool_name, s, s

    parts = []
    for k in list(args.keys())[:2]:
        v = _redact_if_sensitive(str(args[k]))
        parts.append(f"{k}={_clean_one_line(v, 32)}")
    s = ", ".join(parts)
    return tool_name, s, s


@dataclass
class ActionEvent:
    step_index: int
    tool: str
    arg_summary: str
    detail_arg_summary: str = ""
    ok: bool = True
    status: str = "ok"
    exit_code: int | None = None
    run_id: str | None = None
    result_note: str = ""
    viewed_image: bool = False
    media_uris: list[str] = field(default_factory=list)
    repeat_count: int = 1


@dataclass
class ErrorEvent:
    step_index: int
    tool: str
    code: str
    detail: str


@dataclass
class TranscriptBrief:
    conversation_id: str
    transcript_path: str
    is_subagent: bool
    parent_conversation_id: str | None
    task_excerpt: str
    models: list[str]
    step_range: tuple[int, int]
    duration_seconds: float | None
    total_planner_turns: int
    total_tool_calls: int
    input_tokens: int
    cache_read_tokens: int
    output_tokens: int
    stripped_thinking_entries: int
    stripped_thinking_chars: int
    schema_reads_collapsed: int
    screenshot_views_merged: int
    actions: list[ActionEvent]
    errors: list[ErrorEvent]
    modified_files: list[str]
    test_results: list[str]
    key_run_ids: list[str]
    collage_media_ids: list[str]
    latest_media_id: str | None
    media_count: int
    final_message: str
    git_diff_stat: str | None
    source_bytes: int
    source_full_bytes: int
    source_est_tokens: int
    source_full_est_tokens: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def resolve_transcript_path(
    conversation_id: str | None = None,
    transcript_path: str | Path | None = None,
    brain_root: Path = DEFAULT_BRAIN_ROOT,
) -> Path:
    if transcript_path:
        p = Path(transcript_path).expanduser().resolve()
        if p.is_file():
            return p
        raise FileNotFoundError(f"Transcript file not found: {p}")
    if not conversation_id:
        raise ValueError("Either conversation_id or transcript_path must be provided.")
    # Allow exact ID or unique prefix match inside brain_root
    direct = brain_root / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
    if direct.is_file():
        return direct
    matches = sorted(brain_root.glob(f"{conversation_id}*/.system_generated/logs/transcript.jsonl"))
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous conversation_id prefix {conversation_id!r}: {len(matches)} matches")
    raise FileNotFoundError(f"No transcript found for conversation_id={conversation_id!r} under {brain_root}")


def _extract_git_diff_stat(cwd: str | Path | None) -> str | None:
    if not cwd:
        return None
    p = Path(cwd)
    if not p.is_dir():
        return None
    try:
        proc = subprocess.run(
            ["git", "diff", "--stat"],
            cwd=str(p),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0:
            return None
        out = proc.stdout.strip()
        if not out:
            return None
        lines = out.splitlines()
        if len(lines) > 12:
            lines = lines[:10] + [f"... ({len(lines) - 11} more files)", lines[-1]]
        return "\n".join(lines)
    except Exception:
        return None


def parse_transcript_brief(
    transcript_path: str | Path,
    *,
    since_step: int = 0,
    max_actions: int = 60,
    include_git_diff: bool = False,
    cwd: str | Path | None = None,
) -> TranscriptBrief:
    path = Path(transcript_path).expanduser().resolve()
    full_path = path.with_name("transcript_full.jsonl")

    raw_text = path.read_text(encoding="utf-8")
    source_bytes = len(raw_text.encode("utf-8"))
    source_est_tokens = estimate_tokens(raw_text)

    if full_path.is_file():
        source_full_bytes = full_path.stat().st_size
        # Avoid reading huge full files into memory; approximate ~3.6 bytes/token
        source_full_est_tokens = max(source_est_tokens, int(round(source_full_bytes / 3.6)))
    else:
        source_full_bytes = source_bytes
        source_full_est_tokens = source_est_tokens

    # Derive conversation_id from .../brain/<cid>/.system_generated/logs/transcript.jsonl
    cid = path.parent.name
    parts = path.parts
    if "brain" in parts:
        b_idx = parts.index("brain")
        if b_idx + 1 < len(parts):
            cid = parts[b_idx + 1]

    rows: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        rows.append(json.loads(line))

    is_subagent = False
    parent_cid: str | None = None
    task_excerpt = ""
    if rows:
        first = rows[0]
        first_content = str(first.get("content") or "")
        if first.get("type") == "SYSTEM_MESSAGE":
            m_sender = _SENDER_RE.search(first_content)
            if m_sender:
                is_subagent = True
                parent_cid = m_sender.group(1)
            m_msg = re.search(r"content=(.+)", first_content, re.DOTALL)
            if m_msg:
                task_excerpt = _clean_one_line(m_msg.group(1), 110)
        elif first.get("type") == "USER_INPUT":
            cleaned = re.sub(r"</?USER_REQUEST>", "", first_content).strip()
            task_excerpt = _clean_one_line(cleaned, 110)

    models_seen: list[str] = []
    input_tokens = 0
    cache_read_tokens = 0
    output_tokens = 0
    stripped_thinking_entries = 0
    stripped_thinking_chars = 0
    total_planner_turns = 0
    total_tool_calls = 0
    schema_reads_collapsed = 0
    screenshot_views_merged = 0

    actions: list[ActionEvent] = []
    errors: list[ErrorEvent] = []
    modified_files_set: list[str] = []
    test_results: list[str] = []
    key_run_ids: list[str] = []
    collage_media_ids: list[str] = []
    latest_media_id: str | None = None
    media_count = 0
    final_message = ""

    min_step: int | None = None
    max_step: int | None = None
    first_ts: datetime | None = None
    last_ts: datetime | None = None

    n_rows = len(rows)
    i = 0
    while i < n_rows:
        row = rows[i]
        step_idx = int(row.get("step_index") or 0)
        if step_idx < since_step:
            i += 1
            continue

        if min_step is None or step_idx < min_step:
            min_step = step_idx
        if max_step is None or step_idx > max_step:
            max_step = step_idx

        ts = _parse_iso_ts(row.get("created_at"))
        if ts:
            if first_ts is None:
                first_ts = ts
            last_ts = ts

        rtype = row.get("type")
        if rtype != "PLANNER_RESPONSE":
            i += 1
            continue

        total_planner_turns += 1
        model = row.get("model")
        if model and model not in models_seen:
            models_seen.append(str(model))
        input_tokens += int(row.get("input_tokens") or 0)
        cache_read_tokens += int(row.get("cache_read_tokens") or 0)
        output_tokens += int(row.get("output_tokens") or 0)

        # Physically strip thinking: count only, never store text
        thinking_val = row.get("thinking")
        if isinstance(thinking_val, str) and thinking_val:
            stripped_thinking_entries += 1
            stripped_thinking_chars += len(thinking_val)

        # Plaintext content from model (non-thinking)
        content_txt = str(row.get("content") or "").strip()
        if content_txt:
            final_message = _clean_one_line(content_txt, 220)

        tcs = row.get("tool_calls") or []
        if not tcs:
            i += 1
            continue

        # Collect immediately following GENERIC result rows matching this turn's tool_calls
        resp_indices: list[int] = []
        j = i + 1
        while j < n_rows and len(resp_indices) < len(tcs) and rows[j].get("type") == "GENERIC":
            resp_indices.append(j)
            j += 1

        for tc_pos, tc in enumerate(tcs):
            total_tool_calls += 1
            raw_name = str(tc.get("name") or "unknown")
            args = _unwrap_args(tc.get("args"))
            resp_row = rows[resp_indices[tc_pos]] if tc_pos < len(resp_indices) else None
            resp_line_idx = resp_indices[tc_pos] if tc_pos < len(resp_indices) else -1
            resp_step = int(resp_row.get("step_index") or step_idx) if resp_row else step_idx
            resp_body = _strip_timestamp_header(str(resp_row.get("content") or "")) if resp_row else ""
            resp_media = [m.get("uri", "") for m in (resp_row.get("media") or []) if m.get("uri")] if resp_row else []
            media_count += len(resp_media)

            if raw_name in ("edit_file", "write_file"):
                p_str = str(args.get("Path") or "")
                if p_str:
                    rel_name = Path(p_str).name
                    if rel_name not in modified_files_set:
                        modified_files_set.append(rel_name)

            # Collapse MCP tool schema bootstrap reads
            if raw_name == "read_file":
                p_str = str(args.get("Path") or "")
                if _MCP_SCHEMA_PATH_RE.search(p_str):
                    schema_reads_collapsed += 1
                    continue
                # Merge screenshot inspection into the preceding MCP action
                if (
                    (_IMAGE_PATH_RE.search(p_str) or resp_media)
                    and actions
                    and actions[-1].tool.startswith("mcp:")
                    and not actions[-1].viewed_image
                ):
                    actions[-1].viewed_image = True
                    if resp_media:
                        actions[-1].media_uris.extend(resp_media)
                    screenshot_views_merged += 1
                    continue

            display_tool, arg_summary, full_arg_summary = _summarize_tool_args(raw_name, args)
            ev = ActionEvent(
                step_index=resp_step,
                tool=display_tool,
                arg_summary=arg_summary,
                detail_arg_summary=full_arg_summary,
                media_uris=resp_media,
            )

            # Parse tool outcome
            if resp_row is not None:
                ec = resp_row.get("exit_code")
                if ec is not None:
                    ev.exit_code = int(ec)
                    if ev.exit_code != 0:
                        ev.ok = False
                        ev.status = f"exit={ev.exit_code}"
                        err_snippet = _extract_error_snippet(resp_body)
                        ev.result_note = err_snippet
                        errors.append(
                            ErrorEvent(
                                step_index=resp_step,
                                tool=display_tool,
                                code=f"exit={ev.exit_code}",
                                detail=err_snippet,
                            )
                        )
                if raw_name == "run_command" and resp_body:
                    m_test = _TEST_SUMMARY_RE.search(resp_body)
                    if m_test:
                        res_str = _clean_one_line(m_test.group(1), 80)
                        ev.result_note = (f"{ev.result_note} | " if ev.result_note else "") + res_str
                        test_results.append(f"s{resp_step}: {res_str}")

                if raw_name == "call_mcp_tool":
                    mcp_info = _extract_mcp_fields(resp_body)
                    # Selectively read full line only when truncated & critical (error / subtask_control)
                    truncated = "content" in (resp_row.get("truncated_fields") or [])
                    if truncated and (
                        display_tool == "mcp:subtask_control"
                        or mcp_info.get("ok") is False
                        or mcp_info.get("status") not in (None, "ok")
                    ):
                        full_row = _read_specific_jsonl_line(full_path, resp_line_idx)
                        if full_row:
                            mcp_info.update(
                                _extract_mcp_fields(_strip_timestamp_header(str(full_row.get("content") or "")))
                            )

                    if mcp_info.get("run_id"):
                        ev.run_id = str(mcp_info["run_id"])
                        key_run_ids.append(ev.run_id)
                    if mcp_info.get("media_id"):
                        latest_media_id = str(mcp_info["media_id"])
                    if mcp_info.get("latest_media_id"):
                        latest_media_id = str(mcp_info["latest_media_id"])
                    if mcp_info.get("collage_media_id"):
                        cmid = str(mcp_info["collage_media_id"])
                        if cmid not in collage_media_ids:
                            collage_media_ids.append(cmid)

                    st = str(mcp_info.get("status") or ("ok" if mcp_info.get("ok", True) else "error"))
                    ev.status = st
                    if mcp_info.get("ok") is False or st in ("error", "checkpoint", "escalate", "need_human", "blocked"):
                        if mcp_info.get("ok") is False or st == "error":
                            ev.ok = False
                        code = str(mcp_info.get("error_code") or mcp_info.get("trigger") or st)
                        detail = _clean_one_line(str(mcp_info.get("summary") or mcp_info.get("error") or resp_body), 100)
                        ev.result_note = detail
                        errors.append(
                            ErrorEvent(
                                step_index=resp_step,
                                tool=display_tool,
                                code=code,
                                detail=detail,
                            )
                        )
                    elif mcp_info.get("summary"):
                        ev.result_note = _compact_mcp_ok_summary(display_tool, str(mcp_info["summary"]))

                elif resp_row.get("status") not in (None, "DONE"):
                    ev.ok = False
                    ev.status = str(resp_row.get("status"))
                    errors.append(
                        ErrorEvent(
                            step_index=resp_step,
                            tool=display_tool,
                            code=ev.status,
                            detail=_clean_one_line(resp_body, 90),
                        )
                    )

            # Collapse consecutive identical read-only calls or consecutive image reads
            if (
                actions
                and ev.ok
                and actions[-1].ok
                and ev.tool == "read_file"
                and actions[-1].tool == "read_file"
                and _IMAGE_PATH_RE.search(ev.arg_summary)
                and (_IMAGE_PATH_RE.search(actions[-1].arg_summary) or actions[-1].arg_summary.startswith("images:"))
            ):
                actions[-1].repeat_count += 1
                if not actions[-1].arg_summary.startswith("images:"):
                    actions[-1].arg_summary = f"images:{actions[-1].arg_summary}..{ev.arg_summary}"
                else:
                    prefix = actions[-1].arg_summary.split("..")[0]
                    actions[-1].arg_summary = f"{prefix}..{ev.arg_summary}"
            elif (
                actions
                and ev.ok
                and actions[-1].ok
                and ev.tool in ("read_file", "search_web", "mcp:observe")
                and actions[-1].tool == ev.tool
                and actions[-1].arg_summary == ev.arg_summary
            ):
                actions[-1].repeat_count += 1
            else:
                actions.append(ev)

        i = j

    duration_s: float | None = None
    if first_ts and last_ts:
        duration_s = round(max(0.0, (last_ts - first_ts).total_seconds()), 1)

    # Cap action list while always keeping head, tail, and every abnormal step
    capped_actions = _cap_actions(actions, max_actions=max_actions)

    git_stat = _extract_git_diff_stat(cwd) if include_git_diff else None

    return TranscriptBrief(
        conversation_id=cid,
        transcript_path=str(path),
        is_subagent=is_subagent,
        parent_conversation_id=parent_cid,
        task_excerpt=task_excerpt,
        models=models_seen,
        step_range=(min_step or 0, max_step or 0),
        duration_seconds=duration_s,
        total_planner_turns=total_planner_turns,
        total_tool_calls=total_tool_calls,
        input_tokens=input_tokens,
        cache_read_tokens=cache_read_tokens,
        output_tokens=output_tokens,
        stripped_thinking_entries=stripped_thinking_entries,
        stripped_thinking_chars=stripped_thinking_chars,
        schema_reads_collapsed=schema_reads_collapsed,
        screenshot_views_merged=screenshot_views_merged,
        actions=capped_actions,
        errors=errors,
        modified_files=modified_files_set,
        test_results=test_results,
        key_run_ids=key_run_ids[-12:],
        collage_media_ids=collage_media_ids,
        latest_media_id=latest_media_id,
        media_count=media_count,
        final_message=final_message,
        git_diff_stat=git_stat,
        source_bytes=source_bytes,
        source_full_bytes=source_full_bytes,
        source_est_tokens=source_est_tokens,
        source_full_est_tokens=source_full_est_tokens,
    )


def _compact_mcp_ok_summary(tool: str, summary: str) -> str:
    """Strip repetitive boilerplate (backend names, pixel coords) from ok MCP summaries."""
    s = _clean_one_line(summary, 90)
    if not s:
        return ""
    if tool == "mcp:observe" and "屏幕" in s:
        m = re.search(r"前台\s*(\S+)", s)
        return f"fg={m.group(1)}" if m else ""
    if tool in ("mcp:tap", "mcp:double_tap", "mcp:long_press"):
        m_norm = re.search(r"norm=\[\s*([\d.]+)\s*,\s*([\d.]+)\s*\]", s)
        chg = "changed" if "画面已变化" in s else ("unchanged" if "未变化" in s or "无变化" in s else "")
        bits = []
        if m_norm:
            bits.append(f"({int(round(float(m_norm.group(1))))},{int(round(float(m_norm.group(2))))})")
        if chg:
            bits.append(chg)
        if bits:
            return " ".join(bits)
    if tool == "mcp:run_script":
        return _clean_one_line(s, 72)
    if tool == "mcp:swipe":
        if "画面已变化" in s:
            return "changed"
        if "未变化" in s or "无变化" in s:
            return "unchanged"
    return _clean_one_line(s, 52)


def _extract_error_snippet(body: str) -> str:
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    # Skip boilerplate "Command exited with code ..." / "Command output:"
    filtered = [
        ln
        for ln in lines
        if not ln.startswith("Command exited with code") and ln != "Command output:"
    ]
    for ln in reversed(filtered):
        if any(k in ln for k in ("Error", "Exception", "FAILED", "Traceback", "denied", "not found", "ERROR")):
            return _clean_one_line(ln, 100)
    if filtered:
        return _clean_one_line(filtered[-1], 100)
    return _clean_one_line(body, 100)


def _cap_actions(actions: list[ActionEvent], max_actions: int) -> list[ActionEvent]:
    if max_actions <= 0 or len(actions) <= max_actions:
        return actions
    head_n = max(4, max_actions // 3)
    tail_n = max(6, max_actions - head_n)
    keep_idx: set[int] = set(range(head_n)) | set(range(len(actions) - tail_n, len(actions)))
    for idx, ev in enumerate(actions):
        if not ev.ok or ev.status not in ("ok", "DONE"):
            keep_idx.add(idx)
    out: list[ActionEvent] = []
    prev_kept = -1
    for idx in sorted(keep_idx):
        if prev_kept >= 0 and idx - prev_kept > 1:
            skipped = idx - prev_kept - 1
            out.append(
                ActionEvent(
                    step_index=actions[idx].step_index,
                    tool="...",
                    arg_summary=f"omitted {skipped} routine ok steps",
                )
            )
        out.append(actions[idx])
        prev_kept = idx
    return out


def render_markdown(brief: TranscriptBrief) -> str:
    """Render a compact, parent-friendly Markdown briefing (~200-600 tokens)."""
    role_tag = f"SUBAGENT (parent={brief.parent_conversation_id[:8]})" if brief.is_subagent else "MAIN"
    models_str = ", ".join(brief.models) if brief.models else "unknown"
    dur_str = f"{brief.duration_seconds:.1f}s" if brief.duration_seconds is not None else "n/a"
    total_in = brief.input_tokens + brief.cache_read_tokens
    cache_pct = (100.0 * brief.cache_read_tokens / total_in) if total_in > 0 else 0.0

    lines: list[str] = [
        f"## Subagent Brief `{brief.conversation_id[:8]}` [{role_tag}]",
        (
            f"- **Overview**: model=`{models_str}` | steps=`{brief.step_range[0]}..{brief.step_range[1]}` | "
            f"turns=`{brief.total_planner_turns}` | tools=`{brief.total_tool_calls}` | "
            f"errors=`{len(brief.errors)}` | dur=`{dur_str}`"
        ),
        (
            f"- **Tokens**: in=`{brief.input_tokens:,}` + cache=`{brief.cache_read_tokens:,}` ({cache_pct:.0f}% hit) | "
            f"out=`{brief.output_tokens:,}` | stripped_thinking=`{brief.stripped_thinking_entries}` ({brief.stripped_thinking_chars:,} chars)"
        ),
    ]
    if brief.task_excerpt:
        lines.append(f"- **Task**: {brief.task_excerpt}")
    if brief.schema_reads_collapsed or brief.screenshot_views_merged:
        lines.append(
            f"- **Noise Folded**: mcp_schema_reads=`{brief.schema_reads_collapsed}`, "
            f"screenshot_reads_merged=`{brief.screenshot_views_merged}`"
        )

    if brief.actions:
        lines.append("")
        lines.append("### Tool Trace")
        for ev in brief.actions:
            if ev.tool == "...":
                lines.append(f"- `...` ({ev.arg_summary})")
                continue
            is_clean_ok = ev.ok and ev.status == "ok"
            icon = "✅" if is_clean_ok else ("⚠️" if ev.ok else "❌")
            rep = f" ×{ev.repeat_count}" if ev.repeat_count > 1 else ""
            eye = " 👁" if ev.viewed_image else ""
            rid = f" [{ev.run_id}]" if ev.run_id else ""
            note = f" → {ev.result_note}" if (ev.result_note and is_clean_ok) else (f" [{ev.status}]" if not is_clean_ok else "")
            chosen_arg = ev.arg_summary if is_clean_ok else (ev.detail_arg_summary or ev.arg_summary)
            arg_part = f"({chosen_arg})" if chosen_arg else ""
            lines.append(f"- `s{ev.step_index}` {icon} `{ev.tool}`{arg_part}{rep}{eye}{rid}{note}")

    if brief.errors:
        lines.append("")
        lines.append(f"### Errors & Alerts ({len(brief.errors)})")
        for err in brief.errors[:10]:
            lines.append(f"- `s{err.step_index}` `{err.tool}` [{err.code}]: {err.detail}")
        if len(brief.errors) > 10:
            lines.append(f"- ... (+{len(brief.errors) - 10} more)")

    if brief.modified_files:
        lines.append("")
        lines.append(f"### Files Modified ({len(brief.modified_files)})")
        lines.append("- " + ", ".join(f"`{f}`" for f in brief.modified_files))

    if brief.test_results:
        lines.append("")
        lines.append("### Test Signals")
        for tr in brief.test_results[-5:]:
            lines.append(f"- {tr}")

    if brief.git_diff_stat:
        lines.append("")
        lines.append("### Git Diff Stat")
        lines.append("```text")
        lines.append(brief.git_diff_stat)
        lines.append("```")

    if brief.collage_media_ids or brief.latest_media_id:
        lines.append("")
        media_bits: list[str] = []
        if brief.collage_media_ids:
            media_bits.append("collages=" + ", ".join(f"`{m}`" for m in brief.collage_media_ids))
        if brief.latest_media_id:
            media_bits.append(f"latest=`{brief.latest_media_id}`")
        lines.append("- **Media**: " + " | ".join(media_bits))

    if brief.final_message:
        lines.append("")
        lines.append(f"- **Final Note**: {brief.final_message}")

    rendered = "\n".join(lines).strip() + "\n"
    brief_tokens = estimate_tokens(rendered)
    ratio_compact = (brief.source_est_tokens / brief_tokens) if brief_tokens else 0.0
    ratio_full = (brief.source_full_est_tokens / brief_tokens) if brief_tokens else 0.0
    footer = (
        f"\n> Compression: brief ~`{brief_tokens}` tok "
        f"vs compact ~`{brief.source_est_tokens:,}` tok (`{ratio_compact:.1f}x`) "
        f"/ full ~`{brief.source_full_est_tokens:,}` tok (`{ratio_full:.1f}x`)\n"
    )
    return rendered + footer
