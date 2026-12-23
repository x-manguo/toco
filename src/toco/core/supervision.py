"""Shared supervision core for Big-Small collaborative mobile execution.

Used identically by:
1. Shell A Antigravity Plugin (`toco-mobile` MCP Server: L3 Main Agent <-> L2 `toco-operator`),
   with atomic SQLite WAL persistence via `RunStore` so parent/subagent processes always stay synced.
2. MobileWorld collaborative adapter (`benchmarks/mobileworld/toco_collab_agent.py`),
   driving `Gemini-4-Hydrogen` (Supervisor) <-> `Gemini-3.5-Flash-Lite` (Worker) at 0 env steps.

Zero extra LLM tokens for monitoring: all change detection, status-bar masking, 64-bit dHash
page-loop detection, red-dot/arrow action annotation, and keyframe collage synthesis run locally.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
from typing import Any, Literal
import uuid

from PIL import Image, ImageChops, ImageDraw, ImageStat

from toco.core.coords import norm_to_pixel
from toco.storage.media import MediaStore, build_keyframe_collage

SubtaskStatus = Literal[
    "idle",
    "worker_active",
    "checkpoint_locked",
    "escalated_locked",
    "awaiting_review",
    "supervisor_takeover",
]


def mask_system_bars(
    img: Image.Image,
    *,
    top_ratio: float = 0.045,
    bottom_ratio: float = 0.025,
) -> Image.Image:
    """Crop away Android status bar (clock/battery ticks) and bottom gesture bar."""
    w, h = img.size
    if h < 40 or w < 20:
        return img.convert("RGB")
    y0 = min(h - 2, max(0, int(round(h * top_ratio))))
    y1 = max(y0 + 1, int(round(h * (1.0 - bottom_ratio))))
    return img.convert("RGB").crop((0, y0, w, y1))


def compute_masked_screen_change(
    before_img: Image.Image,
    after_img: Image.Image,
    *,
    top_ratio: float = 0.045,
    bottom_ratio: float = 0.025,
) -> dict[str, Any]:
    """Pure-vision frame difference immune to status-bar clock/signal updates."""
    b_crop = mask_system_bars(before_img, top_ratio=top_ratio, bottom_ratio=bottom_ratio)
    a_crop = mask_system_bars(after_img, top_ratio=top_ratio, bottom_ratio=bottom_ratio)

    bw, bh = b_crop.size
    if bw >= bh:
        tw, th = 220, max(96, int(round(220 * bh / max(1, bw))))
    else:
        th, tw = 220, max(96, int(round(220 * bw / max(1, bh))))

    b = b_crop.resize((tw, th), Image.Resampling.BILINEAR)
    a = a_crop.resize((tw, th), Image.Resampling.BILINEAR)
    diff = ImageChops.difference(b, a)
    mean_delta = sum(ImageStat.Stat(diff).mean) / 3.0

    raw_pixels = list(diff.get_flattened_data() if hasattr(diff, "get_flattened_data") else diff.getdata())
    total_px = max(1, tw * th)
    changed_flags = [1 if max(px) > 20 else 0 for px in raw_pixels]
    changed_ratio = sum(changed_flags) / float(total_px)

    grid_x = 8 if tw <= th else max(8, min(16, int(round(8.0 * tw / max(1, th)))))
    grid_y = 8 if th < tw else max(8, min(16, int(round(8.0 * th / max(1, tw)))))
    xs = [int(round(i * tw / grid_x)) for i in range(grid_x + 1)]
    ys = [int(round(j * th / grid_y)) for j in range(grid_y + 1)]
    max_tile_ratio = 0.0
    max_tile_delta = 0.0
    for gy in range(grid_y):
        y0, y1 = ys[gy], ys[gy + 1]
        if y1 <= y0:
            continue
        for gx in range(grid_x):
            x0, x1 = xs[gx], xs[gx + 1]
            if x1 <= x0:
                continue
            tile_n = (x1 - x0) * (y1 - y0)
            tile_changed = 0
            tile_sum = 0
            for yy in range(y0, y1):
                row_off = yy * tw
                for xx in range(row_off + x0, row_off + x1):
                    tile_changed += changed_flags[xx]
                    p = raw_pixels[xx]
                    tile_sum += p[0] + p[1] + p[2]
            t_ratio = tile_changed / float(tile_n)
            t_delta = tile_sum / float(tile_n * 3)
            if t_ratio > max_tile_ratio:
                max_tile_ratio = t_ratio
            if t_delta > max_tile_delta:
                max_tile_delta = t_delta

    local_changed = bool(max_tile_ratio > 0.03 and max_tile_delta > 2.5)
    return {
        "mean_pixel_delta": round(mean_delta, 3),
        "changed_ratio": round(changed_ratio, 4),
        "max_tile_changed_ratio": round(max_tile_ratio, 4),
        "max_tile_mean_delta": round(max_tile_delta, 3),
        "screen_changed": bool(mean_delta > 4.5 or changed_ratio > 0.008 or local_changed),
    }


def compute_masked_dhash(
    img: Image.Image,
    *,
    top_ratio: float = 0.045,
    bottom_ratio: float = 0.025,
) -> str:
    """Compute a 64-bit difference hash (16 hex chars) on status-bar-masked grayscale image."""
    cropped = mask_system_bars(img, top_ratio=top_ratio, bottom_ratio=bottom_ratio)
    gray = cropped.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    px = list(gray.get_flattened_data() if hasattr(gray, "get_flattened_data") else gray.getdata())
    bits = 0
    for row in range(8):
        off = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if px[off + col] > px[off + col + 1] else 0)
    return f"{bits:016x}"


def dhash_hamming(hash_a: str, hash_b: str) -> int:
    """Hamming distance between two 16-hex-char 64-bit dHashes."""
    if not hash_a or not hash_b:
        return 64
    try:
        return (int(hash_a, 16) ^ int(hash_b, 16)).bit_count()
    except ValueError:
        return 64


def draw_action_marker(
    img: Image.Image,
    action: str,
    *,
    point_norm: list[float] | tuple[float, float] | None = None,
    start_norm: list[float] | tuple[float, float] | None = None,
    end_norm: list[float] | tuple[float, float] | None = None,
) -> Image.Image:
    """Render high-contrast red-dot crosshair (tap) or start->end arrow (swipe) onto a copy of `img`."""
    canvas = img.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)
    w, h = canvas.size
    radius = max(14, int(round(min(w, h) * 0.022)))
    stroke = max(3, int(round(min(w, h) * 0.005)))

    if start_norm is not None and end_norm is not None:
        sx, sy = norm_to_pixel(float(start_norm[0]), float(start_norm[1]), (w, h))
        ex, ey = norm_to_pixel(float(end_norm[0]), float(end_norm[1]), (w, h))
        # White halo underneath for contrast on both light and dark UIs
        draw.line((sx, sy, ex, ey), fill=(255, 255, 255), width=stroke + 4)
        draw.line((sx, sy, ex, ey), fill=(239, 68, 68), width=stroke + 1)
        r0 = max(8, radius // 2)
        draw.ellipse((sx - r0, sy - r0, sx + r0, sy + r0), fill=(239, 68, 68), outline=(255, 255, 255), width=2)
        # Arrowhead at end point
        ang = math.atan2(ey - sy, ex - sx)
        ah = max(16, int(round(radius * 1.15)))
        for delta_ang in (2.55, -2.55):
            ax = ex + ah * math.cos(ang + delta_ang)
            ay = ey + ah * math.sin(ang + delta_ang)
            draw.line((ex, ey, ax, ay), fill=(255, 255, 255), width=stroke + 4)
            draw.line((ex, ey, ax, ay), fill=(239, 68, 68), width=stroke + 1)
        return canvas

    if point_norm is not None:
        px, py = norm_to_pixel(float(point_norm[0]), float(point_norm[1]), (w, h))
        outer = int(round(radius * 1.45))
        draw.ellipse((px - outer, py - outer, px + outer, py + outer), outline=(255, 255, 255), width=stroke + 3)
        draw.ellipse((px - outer, py - outer, px + outer, py + outer), outline=(239, 68, 68), width=stroke)
        inner = max(5, radius // 3)
        draw.ellipse((px - inner, py - inner, px + inner, py + inner), fill=(239, 68, 68), outline=(255, 255, 255), width=2)
        arm = int(round(outer * 1.4))
        draw.line((px - arm, py, px - outer + 2, py), fill=(239, 68, 68), width=stroke)
        draw.line((px + outer - 2, py, px + arm, py), fill=(239, 68, 68), width=stroke)
        draw.line((px, py - arm, px, py - outer + 2), fill=(239, 68, 68), width=stroke)
        draw.line((px, py + outer - 2, px, py + arm), fill=(239, 68, 68), width=stroke)
        return canvas

    return canvas


def compress_thought(raw_thought: str | None, *, max_chars: int = 110) -> str:
    """Distill verbose model thoughts into one compact, high-signal decision intent line."""
    text = (raw_thought or "").strip()
    if not text:
        return ""
    # Drop markdown headings like "**Analyzing Screen**" while preserving meaningful sentences
    cleaned = re.sub(r"\*\*[^*\n]{1,60}\*\*", " ", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    # Prefer the concluding intent sentence when multiple sentences exist (last part usually states next move)
    sentences = [s.strip() for s in re.split(r"(?<=[。.!?])\s+", cleaned) if s.strip()]
    if len(sentences) >= 2:
        tail = sentences[-1]
        if 12 <= len(tail) <= max_chars:
            return tail
        if len(tail) > max_chars:
            return tail[: max_chars - 1].rstrip() + "…"
    return cleaned[: max_chars - 1].rstrip() + "…"


@dataclass
class StepRecord:
    step: int
    actor: Literal["L2", "L3"]
    tool: str
    args_brief: str
    intent: str = ""
    raw_thought: str = ""
    screen_changed: bool = True
    changed_ratio: float = 0.0
    dhash: str = ""
    before_media_id: str | None = None
    after_media_id: str | None = None
    marked_media_id: str | None = None
    point_norm: list[float] | None = None
    start_norm: list[float] | None = None
    end_norm: list[float] | None = None
    readonly_notes: list[str] = field(default_factory=list)
    run_id: str = ""
    anomaly: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "actor": self.actor,
            "tool": self.tool,
            "args_brief": self.args_brief,
            "intent": self.intent,
            "raw_thought": self.raw_thought,
            "screen_changed": self.screen_changed,
            "changed_ratio": self.changed_ratio,
            "dhash": self.dhash,
            "before_media_id": self.before_media_id,
            "after_media_id": self.after_media_id,
            "marked_media_id": self.marked_media_id,
            "point_norm": self.point_norm,
            "start_norm": self.start_norm,
            "end_norm": self.end_norm,
            "readonly_notes": list(self.readonly_notes),
            "run_id": self.run_id,
            "anomaly": self.anomaly,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StepRecord":
        return cls(
            step=int(data.get("step", 0)),
            actor="L3" if data.get("actor") == "L3" else "L2",
            tool=str(data.get("tool", "")),
            args_brief=str(data.get("args_brief", "")),
            intent=str(data.get("intent", "")),
            raw_thought=str(data.get("raw_thought", "")),
            screen_changed=bool(data.get("screen_changed", True)),
            changed_ratio=float(data.get("changed_ratio", 0.0)),
            dhash=str(data.get("dhash", "")),
            before_media_id=data.get("before_media_id"),
            after_media_id=data.get("after_media_id"),
            marked_media_id=data.get("marked_media_id"),
            point_norm=data.get("point_norm"),
            start_norm=data.get("start_norm"),
            end_norm=data.get("end_norm"),
            readonly_notes=list(data.get("readonly_notes") or []),
            run_id=str(data.get("run_id", "")),
            anomaly=str(data.get("anomaly", "")),
        )


@dataclass
class SubtaskState:
    subtask_id: str = ""
    goal: str = ""
    status: SubtaskStatus = "idle"
    checkpoint_every: int = 9
    unchanged_limit: int = 2
    loop_window: int = 12
    loop_repeat: int = 3
    max_handoffs: int = 3
    steps_since_checkpoint: int = 0
    last_reviewed_step: int = 0
    total_steps: int = 0
    unchanged_streak: int = 0
    type_unchanged_streak: int = 0
    handoff_count: int = 0
    short_escalation_streak: int = 0
    last_trigger: str = ""
    last_collage_id: str | None = None
    last_collage_layout: str = ""
    last_collage_tiles: list[dict[str, Any]] = field(default_factory=list)
    last_latest_media_id: str | None = None
    handover_note: str = ""
    candidate_summary: str = ""
    candidate_answer: str | None = None
    records: list[StepRecord] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "subtask_id": self.subtask_id,
            "goal": self.goal,
            "status": self.status,
            "checkpoint_every": self.checkpoint_every,
            "unchanged_limit": self.unchanged_limit,
            "loop_window": self.loop_window,
            "loop_repeat": self.loop_repeat,
            "max_handoffs": self.max_handoffs,
            "steps_since_checkpoint": self.steps_since_checkpoint,
            "last_reviewed_step": self.last_reviewed_step,
            "total_steps": self.total_steps,
            "unchanged_streak": self.unchanged_streak,
            "type_unchanged_streak": self.type_unchanged_streak,
            "handoff_count": self.handoff_count,
            "short_escalation_streak": self.short_escalation_streak,
            "last_trigger": self.last_trigger,
            "last_collage_id": self.last_collage_id,
            "last_collage_layout": self.last_collage_layout,
            "last_collage_tiles": list(self.last_collage_tiles),
            "last_latest_media_id": self.last_latest_media_id,
            "handover_note": self.handover_note,
            "candidate_summary": self.candidate_summary,
            "candidate_answer": self.candidate_answer,
            "records": [r.to_dict() for r in self.records],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "SubtaskState":
        if not data:
            return cls()
        return cls(
            subtask_id=str(data.get("subtask_id", "")),
            goal=str(data.get("goal", "")),
            status=data.get("status", "idle"),
            checkpoint_every=int(data.get("checkpoint_every", 9)),
            unchanged_limit=int(data.get("unchanged_limit", 2)),
            loop_window=int(data.get("loop_window", 12)),
            loop_repeat=int(data.get("loop_repeat", 3)),
            max_handoffs=int(data.get("max_handoffs", 3)),
            steps_since_checkpoint=int(data.get("steps_since_checkpoint", 0)),
            last_reviewed_step=int(data.get("last_reviewed_step", 0)),
            total_steps=int(data.get("total_steps", 0)),
            unchanged_streak=int(data.get("unchanged_streak", 0)),
            type_unchanged_streak=int(data.get("type_unchanged_streak", 0)),
            handoff_count=int(data.get("handoff_count", 0)),
            short_escalation_streak=int(data.get("short_escalation_streak", 0)),
            last_trigger=str(data.get("last_trigger", "")),
            last_collage_id=data.get("last_collage_id"),
            last_collage_layout=str(data.get("last_collage_layout", "")),
            last_collage_tiles=list(data.get("last_collage_tiles") or []),
            last_latest_media_id=data.get("last_latest_media_id"),
            handover_note=str(data.get("handover_note", "")),
            candidate_summary=str(data.get("candidate_summary", "")),
            candidate_answer=data.get("candidate_answer"),
            records=[StepRecord.from_dict(r) for r in (data.get("records") or [])],
        )


def choose_collage_layout(n: int) -> tuple[int, int]:
    """Choose a tight `(cols, rows)` grid minimizing empty cells (at most 1 blank for n<=9).

    Mapping for 1..9:
      1 -> 1x1 (0 blanks)
      2 -> 2x1 (0 blanks)
      3 -> 3x1 (0 blanks)
      4 -> 2x2 (0 blanks; avoids sparse 3+1)
      5 -> 5x1 (0 blanks; clean horizontal strip)
      6 -> 3x2 (0 blanks)
      7 -> 4x2 (1 blank max)
      8 -> 4x2 (0 blanks)
      9 -> 3x3 (0 blanks; classic 9-panel grid)
    """
    n = max(1, int(n))
    fixed: dict[int, tuple[int, int]] = {
        1: (1, 1),
        2: (2, 1),
        3: (3, 1),
        4: (2, 2),
        5: (5, 1),
        6: (3, 2),
        7: (4, 2),
        8: (4, 2),
        9: (3, 3),
    }
    if n in fixed:
        return fixed[n]
    cols = min(4, math.ceil(math.sqrt(n)))
    rows = math.ceil(n / cols)
    return cols, rows


def _swipe_vertical_dir(rec: StepRecord) -> str | None:
    if rec.tool != "swipe":
        return None
    if rec.start_norm and rec.end_norm and len(rec.start_norm) >= 2 and len(rec.end_norm) >= 2:
        dy = float(rec.end_norm[1]) - float(rec.start_norm[1])
        if abs(dy) >= 60.0:
            return "up" if dy < 0 else "down"
    low = (rec.args_brief or "").lower()
    if "up" in low:
        return "up"
    if "down" in low:
        return "down"
    return None


def detect_scroll_anomaly(
    records: list[StepRecord],
    *,
    since_step: int = 0,
    blind_streak_limit: int = 6,
    osc_window: int = 8,
    osc_reversals: int = 3,
) -> str | None:
    """0-token detector for long blind scrolling or empty up/down scroll oscillation."""
    worker_recs = [r for r in records if r.actor == "L2" and r.step > since_step]
    if len(worker_recs) < 4:
        return None

    # 1. Blind scroll streak: N consecutive swipes with zero intervening taps/typing/zooms
    streak = 0
    for rec in reversed(worker_recs):
        if rec.tool == "swipe" and not rec.readonly_notes:
            streak += 1
        else:
            break
    if streak >= blind_streak_limit:
        steps = [r.step for r in worker_recs[-streak:]]
        return f"BLIND_SCROLL_STREAK({streak}, steps={steps[0]}..{steps[-1]})"

    # 2. Up/down oscillation without edits or clicks in recent window
    recent = worker_recs[-max(4, osc_window) :]
    if all(r.tool in ("swipe", "wait") for r in recent[-4:]):
        dirs: list[tuple[int, str]] = []
        for r in recent:
            if r.tool in ("type_text", "tap", "double_tap", "long_press"):
                dirs.clear()
                continue
            vd = _swipe_vertical_dir(r)
            if vd is not None:
                dirs.append((r.step, vd))
        reversals = sum(1 for i in range(1, len(dirs)) if dirs[i][1] != dirs[i - 1][1])
        if reversals >= osc_reversals and len(dirs) >= 4:
            return f"SCROLL_OSCILLATION(reversals={reversals}, steps={dirs[0][0]}..{dirs[-1][0]})"
    return None


def detect_page_loop(
    records: list[StepRecord],
    *,
    window: int = 12,
    repeat_threshold: int = 3,
    hamming_tol: int = 2,
    leave_tol: int = 8,
) -> str | None:
    """Detect genuine visual page loops (leaving a page and returning 3+ times, A->B->A->B, or 2-6 step cycles).

    Excludes `type_text` steps so sequentially filling form fields on the same screen never
    triggers false-positive page-loop escalations (broken `type_text` is caught by R3).
    """
    worker_recs = [r for r in records if r.actor == "L2" and r.dhash]
    if len(worker_recs) < 4:
        return None
    recent = worker_recs[-max(4, window) :]
    latest = recent[-1]
    if latest.tool == "type_text":
        return None

    # Rule A: latest screen closely matches >= repeat_threshold screens in window,
    # AND there was at least one genuinely distinct page (hamming >= leave_tol) in between.
    match_indices = [
        i for i, r in enumerate(recent) if dhash_hamming(r.dhash, latest.dhash) <= hamming_tol
    ]
    if len(match_indices) >= repeat_threshold:
        first_idx, last_idx = match_indices[0], match_indices[-1]
        left_and_returned = any(
            dhash_hamming(recent[i].dhash, latest.dhash) >= leave_tol
            for i in range(first_idx + 1, last_idx)
        )
        if left_and_returned:
            return f"PAGE_LOOP(steps={[recent[i].step for i in match_indices]})"

    # Rule B: A -> B -> A -> B oscillation across last 4 non-typing steps between distinct pages
    if len(recent) >= 4:
        a1, b1, a2, b2 = recent[-4], recent[-3], recent[-2], recent[-1]
        if any(r.tool == "type_text" for r in (a1, b1, a2, b2)):
            return None
        if (
            dhash_hamming(a1.dhash, a2.dhash) <= hamming_tol
            and dhash_hamming(b1.dhash, b2.dhash) <= hamming_tol
            and dhash_hamming(a2.dhash, b2.dhash) >= leave_tol
        ):
            return f"PAGE_OSCILLATION(S{a1.step}->S{b1.step}->S{a2.step}->S{b2.step})"

    # Rule C: Multi-step periodic cycle (period p in 3..5 repeated twice back-to-back across distinct pages)
    for period in (3, 4, 5):
        if len(recent) < period * 2:
            continue
        seg1 = recent[-2 * period : -period]
        seg2 = recent[-period:]
        if any(r.tool == "type_text" for r in seg1 + seg2):
            continue
        distinct_in_seg = any(
            dhash_hamming(seg2[i].dhash, seg2[0].dhash) >= leave_tol for i in range(1, period)
        )
        if not distinct_in_seg:
            continue
        if all(dhash_hamming(seg1[i].dhash, seg2[i].dhash) <= hamming_tol for i in range(period)):
            return f"MULTI_STEP_CYCLE(period={period}, steps={seg1[0].step}..{seg2[-1].step})"
    return None


def select_diagnostic_keyframes(
    records: list[StepRecord],
    *,
    trigger: str = "",
    max_frames: int = 9,
) -> list[StepRecord]:
    """Choose up to `max_frames` highest-information steps for the 1-image diagnostic collage."""
    valid = [r for r in records if r.marked_media_id or r.before_media_id or r.after_media_id]
    if not valid:
        return []
    if len(valid) <= max_frames:
        return list(valid)

    picked_steps: list[int] = []

    def _add(rec: StepRecord) -> None:
        if rec.step not in picked_steps and len(picked_steps) < max_frames:
            picked_steps.append(rec.step)

    # 1. Always include the most recent steps first (critical current context)
    tail_n = min(4, max(2, max_frames // 2))
    for rec in valid[-tail_n:]:
        _add(rec)

    # 2. First frame of the window (anchor)
    _add(valid[0])

    # 3. Trigger-specific high-value frames
    trig_upper = (trigger or "").upper()
    if "REVIEW" in trig_upper or "FINISH" in trig_upper or "REPORT" in trig_upper:
        typed = [r for r in valid if r.tool == "type_text"]
        for rec in reversed(typed[-2:]):
            _add(rec)
    else:
        anomalies = [r for r in valid if r.anomaly or not r.screen_changed]
        if anomalies:
            _add(anomalies[0])
            if len(anomalies) > 1:
                _add(anomalies[-1])

    # 4. Fill remaining slots evenly from middle transitions (prefer app switches / big changes)
    if len(picked_steps) < max_frames:
        middle = [r for r in valid[1:-tail_n] if r.step not in picked_steps]
        big = [r for r in middle if r.tool == "open_app" or r.changed_ratio >= 0.25]
        pool = big if big else middle
        if pool:
            need = max_frames - len(picked_steps)
            stride = max(1, len(pool) // max(1, need))
            for rec in pool[::stride]:
                _add(rec)
                if len(picked_steps) >= max_frames:
                    break
        if len(picked_steps) < max_frames:
            for rec in middle:
                _add(rec)
                if len(picked_steps) >= max_frames:
                    break

    by_step = {r.step: r for r in valid}
    return [by_step[s] for s in sorted(picked_steps)]


def render_diagnostic_collage(
    media: MediaStore,
    records: list[StepRecord],
    *,
    trigger: str = "",
    since_step: int = 0,
    latest_media_id: str | None = None,
    max_frames: int = 9,
    include_current: bool = True,
    draw_labels: bool = False,
    tile_width: int | None = None,
) -> tuple[str | None, list[int], str, list[dict[str, Any]]]:
    """Render incremental steps since `since_step` (+ optional current screen) into a tight clean collage.

    Returns `(collage_media_id, step_nums, layout_str, tiles_manifest)`.
    Each tile displays ONLY the clean screenshot + red-dot/arrow marker (`draw_labels=False` by default)
    so nothing obscures the UI; exact `(row, col)` -> `step` & `media_id` mappings are returned in
    `tiles_manifest` so L3 can call `view_image(media_id)` whenever a tile needs lossless HD inspection.
    """
    window_recs = [r for r in records if r.step > since_step]
    if not window_recs and records and not latest_media_id:
        window_recs = records[-min(max_frames, len(records)) :]

    valid_recs = [r for r in window_recs if r.marked_media_id or r.before_media_id or r.after_media_id]
    final_latest_mid = latest_media_id or (valid_recs[-1].after_media_id if valid_recs else None)

    # Decide whether to append the post-action CURRENT screen as the final tile
    append_current = bool(include_current and final_latest_mid)
    if append_current and valid_recs and len(valid_recs) == max_frames:
        # If the last step did not change the screen, its marked before-frame already equals current screen
        last_r = valid_recs[-1]
        if not last_r.screen_changed and (last_r.before_media_id == final_latest_mid or last_r.changed_ratio < 0.002):
            append_current = False

    action_budget = max(0, max_frames - (1 if append_current else 0))
    if len(valid_recs) <= action_budget:
        selected = list(valid_recs)
    elif len(valid_recs) == action_budget + 1 and valid_recs[0].marked_media_id is None and valid_recs[0].tool in ("open_app", "wait", "press_key"):
        # Cleanly omit a non-spatial Home-screen launch tile so all 8 in-app marked actions + CURRENT fit in 3x3
        selected = list(valid_recs[1:])
    elif len(valid_recs) == action_budget + 1:
        # Keep the most recent `action_budget` actions + CURRENT (earliest step's screen was previous CURRENT)
        selected = list(valid_recs[1:])
    else:
        selected = select_diagnostic_keyframes(valid_recs, trigger=trigger, max_frames=action_budget)

    tile_specs: list[tuple[Image.Image, str, dict[str, Any]]] = []
    step_nums: list[int] = []
    for rec in selected:
        display_mid = rec.marked_media_id or rec.before_media_id or rec.after_media_id
        if not display_mid:
            continue
        try:
            im = media.load_image(display_mid)
        except Exception:
            continue
        pct = f"d={rec.changed_ratio * 100.0:.1f}%"
        flag = " [!]" if (rec.anomaly or not rec.screen_changed) else ""
        label = f"S{rec.step:02d}[{rec.actor}] {rec.tool} {pct}{flag}"
        tile_specs.append(
            (
                im,
                label,
                {
                    "kind": "step",
                    "step": rec.step,
                    "actor": rec.actor,
                    "tool": rec.tool,
                    "media_id": rec.before_media_id or display_mid,
                    "marked_media_id": rec.marked_media_id,
                    "after_media_id": rec.after_media_id,
                },
            )
        )
        step_nums.append(rec.step)

    if append_current and final_latest_mid:
        try:
            cur_im = media.load_image(final_latest_mid)
            last_step = records[-1].step if records else 0
            tile_specs.append(
                (
                    cur_im,
                    f"CURRENT (after S{last_step:02d})",
                    {
                        "kind": "current",
                        "step": last_step,
                        "media_id": final_latest_mid,
                    },
                )
            )
        except Exception:
            pass

    if not tile_specs:
        return None, [], "", []

    cols, rows = choose_collage_layout(len(tile_specs))
    layout_str = f"{cols}x{rows}"
    tiles_manifest: list[dict[str, Any]] = []
    for idx, (_, _, meta) in enumerate(tile_specs):
        r_idx, c_idx = divmod(idx, cols)
        tiles_manifest.append({"pos": f"({r_idx + 1},{c_idx + 1})", "index": idx + 1, **meta})

    # If only 1 tile and it is already saved (e.g., CURRENT only), avoid unnecessary redraw
    if len(tile_specs) == 1 and not draw_labels:
        single_mid = tiles_manifest[0].get("marked_media_id") or tiles_manifest[0].get("media_id")
        if single_mid:
            return str(single_mid), step_nums, layout_str, tiles_manifest

    eff_tile_w = tile_width if tile_width is not None else (320 if (cols >= 4 or len(tile_specs) >= 7) else 360)
    collage = build_keyframe_collage(
        [(im, lbl) for im, lbl, _ in tile_specs],
        cols=cols,
        tile_width=eff_tile_w,
        header_height=34 if draw_labels else 0,
        padding=8,
    )
    collage_id, _, _ = media.save_image(collage, tag="diag_collage")
    return collage_id, step_nums, layout_str, tiles_manifest


def format_collage_manifest(
    collage_id: str | None,
    layout: str,
    tiles: list[dict[str, Any]],
) -> str:
    """Format compact `(row,col) -> step / media_id` mapping so L3 needs zero overlaid text labels."""
    if not collage_id or not tiles:
        return ""
    lines = [
        f"COLLAGE MAP ({collage_id}, grid={layout}, left-to-right top-to-bottom; red dot/arrow marks each action):"
    ]
    for t in tiles:
        pos = t.get("pos", "")
        if t.get("kind") == "current":
            lines.append(f"  {pos} CURRENT (after S{int(t.get('step', 0)):02d}) -> media_id={t.get('media_id')}")
        else:
            raw_mid = t.get("media_id")
            mk_mid = t.get("marked_media_id")
            mk_part = f", marked={mk_mid}" if mk_mid and mk_mid != raw_mid else ""
            lines.append(
                f"  {pos} S{int(t.get('step', 0)):02d}[{t.get('actor', 'L2')}] {t.get('tool', '')} -> media_id={raw_mid}{mk_part}"
            )
    return "\n".join(lines)


def format_step_ledger(state: SubtaskState, *, max_lines: int = 30) -> str:
    """Format a compact 1-line-per-step ledger (~30-40 tokens/step) for L3 diagnosis."""
    recs = state.records[-max_lines:] if len(state.records) > max_lines else state.records
    lines: list[str] = []
    if len(state.records) > len(recs):
        lines.append(f"... ({len(state.records) - len(recs)} earlier steps omitted; use inspect_run / inspect_worker_step) ...")
    for r in recs:
        pct = f"d={r.changed_ratio * 100.0:4.1f}%"
        ro = f" | ro=[{', '.join(r.readonly_notes[:3])}]" if r.readonly_notes else ""
        anom = f" [{r.anomaly}]" if r.anomaly else ("" if r.screen_changed else " [NO_CHANGE]")
        intent_txt = f' | intent: "{r.intent}"' if r.intent else ""
        run_tag = f" ({r.run_id})" if r.run_id else ""
        lines.append(f"S{r.step:02d} [{r.actor}] {r.tool}({r.args_brief}) | {pct}{anom}{ro}{intent_txt}{run_tag}")
    return "\n".join(lines) if lines else "(no steps recorded yet)"


class SubtaskSupervisor:
    """Cross-process-safe state machine + 0-token Watchdog + forensic packet builder.

    When initialized with `store` (SQLite WAL `RunStore`), every read/write is atomically
    synced through `data/toco.db`, guaranteeing L3 <-> L2 consistency even if the host spawns
    separate stdio MCP server processes for parent and subagent.
    """

    def __init__(
        self,
        *,
        media: MediaStore,
        store: Any | None = None,
        scope_key: str = "active",
    ):
        self.media = media
        self.store = store
        self.scope_key = scope_key
        self._mem_state = SubtaskState()

    def load_state(self) -> SubtaskState:
        if self.store is not None:
            raw = self.store.get_subtask_state(self.scope_key)
            return SubtaskState.from_dict(raw)
        return self._mem_state

    def save_state(self, state: SubtaskState) -> None:
        if self.store is not None:
            self.store.save_subtask_state(state.to_dict(), scope_key=self.scope_key)
        else:
            self._mem_state = state

    def is_active(self) -> bool:
        return self.load_state().status != "idle"

    def start(
        self,
        *,
        goal: str,
        checkpoint_every: int = 9,
        unchanged_limit: int = 2,
        loop_window: int = 12,
        loop_repeat: int = 3,
        max_handoffs: int = 3,
    ) -> dict[str, Any]:
        st = SubtaskState(
            subtask_id=f"st_{uuid.uuid4().hex[:8]}",
            goal=goal.strip(),
            status="worker_active",
            checkpoint_every=max(0, int(checkpoint_every)),
            unchanged_limit=max(1, int(unchanged_limit)),
            loop_window=max(4, int(loop_window)),
            loop_repeat=max(2, int(loop_repeat)),
            max_handoffs=max(1, int(max_handoffs)),
        )
        self.save_state(st)
        return {
            "subtask_id": st.subtask_id,
            "status": st.status,
            "checkpoint_every": st.checkpoint_every,
            "unchanged_limit": st.unchanged_limit,
            "loop_window": st.loop_window,
            "loop_repeat": st.loop_repeat,
            "max_handoffs": st.max_handoffs,
        }

    def check_write_allowed(self) -> dict[str, Any] | None:
        """Return lock packet if worker mutating tools are currently hard-locked by Watchdog/Review."""
        st = self.load_state()
        if st.status in ("checkpoint_locked", "escalated_locked", "awaiting_review"):
            return self._build_packet(st, trigger=st.last_trigger or st.status.upper(), locked=True)
        return None

    def record_step(
        self,
        *,
        tool: str,
        args_brief: str,
        intent: str = "",
        raw_thought: str = "",
        before_img: Image.Image | None,
        after_img: Image.Image | None,
        before_media_id: str | None = None,
        after_media_id: str | None = None,
        point_norm: list[float] | tuple[float, float] | None = None,
        start_norm: list[float] | tuple[float, float] | None = None,
        end_norm: list[float] | tuple[float, float] | None = None,
        readonly_notes: list[str] | None = None,
        run_id: str = "",
    ) -> dict[str, Any]:
        st = self.load_state()
        if st.status == "idle":
            return {"active": False, "status": "idle"}

        actor: Literal["L2", "L3"] = "L3" if st.status == "supervisor_takeover" else "L2"
        st.total_steps += 1
        step_no = st.total_steps

        # Masked visual delta (immune to status-bar clock tick)
        delta: dict[str, Any]
        if before_img is not None and after_img is not None:
            delta = compute_masked_screen_change(before_img, after_img)
        else:
            delta = {"screen_changed": True, "changed_ratio": 0.0, "mean_pixel_delta": 0.0}
        changed = bool(delta["screen_changed"])
        changed_ratio = float(delta["changed_ratio"])
        dhash = compute_masked_dhash(after_img) if after_img is not None else ""

        # Save annotated marked image on before_img for 1-glance diagnostic collages
        marked_id: str | None = None
        if before_img is not None and (point_norm is not None or (start_norm is not None and end_norm is not None)):
            try:
                marked = draw_action_marker(
                    before_img,
                    tool,
                    point_norm=point_norm,
                    start_norm=start_norm,
                    end_norm=end_norm,
                )
                marked_id, _, _ = self.media.save_image(marked, tag=f"mk_s{step_no:02d}")
            except Exception:
                marked_id = None

        clean_intent = (intent or "").strip() or compress_thought(raw_thought, max_chars=110)
        rec = StepRecord(
            step=step_no,
            actor=actor,
            tool=tool,
            args_brief=args_brief[:90],
            intent=clean_intent[:120],
            raw_thought=(raw_thought or "")[:2400],
            screen_changed=changed,
            changed_ratio=changed_ratio,
            dhash=dhash,
            before_media_id=before_media_id,
            after_media_id=after_media_id,
            marked_media_id=marked_id,
            point_norm=[round(float(v), 1) for v in point_norm] if point_norm is not None else None,
            start_norm=[round(float(v), 1) for v in start_norm] if start_norm is not None else None,
            end_norm=[round(float(v), 1) for v in end_norm] if end_norm is not None else None,
            readonly_notes=list(readonly_notes or []),
            run_id=run_id,
        )
        st.records.append(rec)
        if after_media_id:
            st.last_latest_media_id = after_media_id

        # Only enforce Watchdog during WORKER_ACTIVE (L3 takeover runs freely without Watchdog locks)
        trigger: str | None = None
        if st.status == "worker_active":
            st.steps_since_checkpoint += 1
            if tool == "wait":
                # Wait doesn't reset or trigger non-wait streak, just advances checkpoint counter
                pass
            else:
                if changed:
                    st.unchanged_streak = 0
                else:
                    st.unchanged_streak += 1

            if tool == "type_text":
                if not changed and changed_ratio < 0.002:
                    st.type_unchanged_streak += 1
                else:
                    st.type_unchanged_streak = 0
            elif changed:
                st.type_unchanged_streak = 0

            # Evaluate 0-token Watchdog rules in priority order
            if st.type_unchanged_streak >= 2:
                trigger = f"TYPE_TEXT_NO_EFFECT({st.type_unchanged_streak})"
                rec.anomaly = trigger
                st.status = "escalated_locked"
            elif st.unchanged_streak >= st.unchanged_limit:
                trigger = f"UNCHANGED_STREAK({st.unchanged_streak})"
                rec.anomaly = trigger
                st.status = "escalated_locked"
            else:
                loop_hit = detect_page_loop(
                    st.records,
                    window=st.loop_window,
                    repeat_threshold=st.loop_repeat,
                )
                if not loop_hit:
                    loop_hit = detect_scroll_anomaly(
                        st.records,
                        since_step=st.last_reviewed_step,
                    )
                if loop_hit:
                    trigger = loop_hit
                    rec.anomaly = trigger
                    st.status = "escalated_locked"
                elif st.checkpoint_every > 0 and st.steps_since_checkpoint >= st.checkpoint_every:
                    trigger = f"CHECKPOINT({st.steps_since_checkpoint}/{st.checkpoint_every})"
                    st.status = "checkpoint_locked"

            if trigger:
                st.last_trigger = trigger
                if st.status == "escalated_locked":
                    if st.steps_since_checkpoint <= 5 and st.handoff_count > 0:
                        st.short_escalation_streak += 1
                    else:
                        st.short_escalation_streak = 0
                collage_id, selected_steps, layout_str, tiles_manifest = render_diagnostic_collage(
                    self.media,
                    st.records,
                    trigger=trigger,
                    since_step=st.last_reviewed_step,
                    latest_media_id=st.last_latest_media_id,
                    max_frames=9,
                    include_current=True,
                    draw_labels=False,
                )
                st.last_collage_id = collage_id
                st.last_collage_layout = layout_str
                st.last_collage_tiles = tiles_manifest
                self.save_state(st)
                pkt = self._build_packet(st, trigger=trigger, locked=True, collage_steps=selected_steps)
                return {
                    "active": True,
                    "triggered": True,
                    "kind": "checkpoint" if st.status == "checkpoint_locked" else "escalate",
                    "screen_changed": changed,
                    "changed_ratio": changed_ratio,
                    "packet": pkt,
                }

        self.save_state(st)
        remaining = (
            max(0, st.checkpoint_every - st.steps_since_checkpoint)
            if (st.status == "worker_active" and st.checkpoint_every > 0)
            else None
        )
        return {
            "active": True,
            "triggered": False,
            "status": st.status,
            "step": step_no,
            "steps_until_checkpoint": remaining,
            "screen_changed": changed,
            "changed_ratio": changed_ratio,
            "unchanged_streak": st.unchanged_streak,
        }

    def report(
        self,
        *,
        summary: str = "",
        answer: str | None = None,
        latest_media_id: str | None = None,
    ) -> dict[str, Any]:
        """Worker requests L3 review before final task completion."""
        st = self.load_state()
        st.status = "awaiting_review"
        st.last_trigger = "PRE_FINISH_REVIEW"
        st.candidate_summary = (summary or "").strip()
        st.candidate_answer = answer
        if latest_media_id:
            st.last_latest_media_id = latest_media_id
        collage_id, selected_steps, layout_str, tiles_manifest = render_diagnostic_collage(
            self.media,
            st.records,
            trigger="PRE_FINISH_REVIEW",
            since_step=st.last_reviewed_step,
            latest_media_id=st.last_latest_media_id,
            max_frames=9,
            include_current=True,
            draw_labels=False,
        )
        st.last_collage_id = collage_id
        st.last_collage_layout = layout_str
        st.last_collage_tiles = tiles_manifest
        self.save_state(st)
        return self._build_packet(st, trigger="PRE_FINISH_REVIEW", locked=True, collage_steps=selected_steps)

    def takeover(self, *, reason: str = "") -> dict[str, Any]:
        """L3 unlocks the device in supervisor_takeover mode (Watchdog suspended for L3 steps)."""
        st = self.load_state()
        st.status = "supervisor_takeover"
        st.last_reviewed_step = st.total_steps
        st.unchanged_streak = 0
        st.type_unchanged_streak = 0
        if reason:
            st.handover_note = reason.strip()
        self.save_state(st)
        return {
            "subtask_id": st.subtask_id,
            "status": st.status,
            "total_steps": st.total_steps,
            "latest_media_id": st.last_latest_media_id,
            "message": "L3 supervisor takeover active; mutating tools unlocked and logged as [L3].",
        }

    def resume(
        self,
        *,
        checkpoint_every: int | None = None,
        handover_note: str = "",
    ) -> dict[str, Any]:
        """L3 unlocks and hands control back to L2 worker for the next checkpoint window."""
        st = self.load_state()
        st.status = "worker_active"
        st.handoff_count += 1
        st.steps_since_checkpoint = 0
        st.last_reviewed_step = st.total_steps
        st.unchanged_streak = 0
        st.type_unchanged_streak = 0
        if checkpoint_every is not None:
            st.checkpoint_every = max(0, int(checkpoint_every))
        if handover_note:
            st.handover_note = handover_note.strip()
        self.save_state(st)
        return {
            "subtask_id": st.subtask_id,
            "status": st.status,
            "checkpoint_every": st.checkpoint_every,
            "handoff_count": st.handoff_count,
            "max_handoffs": st.max_handoffs,
            "last_reviewed_step": st.last_reviewed_step,
            "handover_note": st.handover_note,
            "message": f"Worker unlocked for next {st.checkpoint_every} steps (handoff {st.handoff_count}/{st.max_handoffs}).",
        }

    def finish(self, *, summary: str = "") -> dict[str, Any]:
        """Close the active subtask and return to transparent IDLE mode."""
        st = self.load_state()
        out = {
            "subtask_id": st.subtask_id,
            "status": "idle",
            "total_steps": st.total_steps,
            "handoff_count": st.handoff_count,
            "summary": summary.strip() or st.candidate_summary,
        }
        self.save_state(SubtaskState())
        return out

    def get_step_detail(self, step_no: int) -> StepRecord | None:
        st = self.load_state()
        for r in st.records:
            if r.step == step_no:
                return r
        return None

    def get_status(self) -> dict[str, Any]:
        st = self.load_state()
        return {
            "subtask_id": st.subtask_id,
            "goal": st.goal,
            "status": st.status,
            "total_steps": st.total_steps,
            "steps_since_checkpoint": st.steps_since_checkpoint,
            "checkpoint_every": st.checkpoint_every,
            "handoff_count": st.handoff_count,
            "max_handoffs": st.max_handoffs,
            "last_trigger": st.last_trigger,
            "last_reviewed_step": st.last_reviewed_step,
            "collage_media_id": st.last_collage_id,
            "collage_layout": st.last_collage_layout,
            "collage_tiles": list(st.last_collage_tiles),
            "collage_map": format_collage_manifest(st.last_collage_id, st.last_collage_layout, st.last_collage_tiles),
            "latest_media_id": st.last_latest_media_id,
            "ledger": format_step_ledger(st),
        }

    def _build_packet(
        self,
        st: SubtaskState,
        *,
        trigger: str,
        locked: bool,
        collage_steps: list[int] | None = None,
    ) -> dict[str, Any]:
        recommend_takeover = (
            st.handoff_count >= st.max_handoffs
            or st.short_escalation_streak >= 2
        )
        pkt: dict[str, Any] = {
            "subtask_id": st.subtask_id,
            "status": st.status,
            "trigger": trigger,
            "locked": locked,
            "total_steps": st.total_steps,
            "steps_since_checkpoint": st.steps_since_checkpoint,
            "last_reviewed_step": st.last_reviewed_step,
            "checkpoint_every": st.checkpoint_every,
            "handoff_count": st.handoff_count,
            "max_handoffs": st.max_handoffs,
            "recommend_takeover": recommend_takeover,
            "collage_media_id": st.last_collage_id,
            "collage_layout": st.last_collage_layout,
            "collage_steps": collage_steps or [],
            "collage_tiles": list(st.last_collage_tiles),
            "collage_map": format_collage_manifest(st.last_collage_id, st.last_collage_layout, st.last_collage_tiles),
            "latest_media_id": st.last_latest_media_id,
            "ledger": format_step_ledger(st),
        }
        if st.candidate_summary:
            pkt["candidate_summary"] = st.candidate_summary
        if st.candidate_answer is not None:
            pkt["candidate_answer"] = st.candidate_answer
        if st.handover_note:
            pkt["handover_note"] = st.handover_note
        return pkt
