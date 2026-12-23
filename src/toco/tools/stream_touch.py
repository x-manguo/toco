"""Closed-loop visual streaming touch controller (`move_until`) powered by Gemini Decision-1.

Supports:
- 1D horizontal/vertical continuous alignment (including non-linear variable-gain sliders with
  visual distractors) using Decision-1 relative alignment judgment + overshoot-damped bisection.
- 2D free-plane target sliding (e.g. long-press radial/pie menu) with post-move visual confirmation.
- Explicit `release=True|False` control so L3 can either let Decision-1 complete end-to-end OR hold
  the finger at the converged spot for upper-layer visual audit before calling `touch_up`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import time
from typing import Any, Literal

from PIL import Image, ImageDraw

from toco.core.coords import norm_box_to_pixel, norm_to_pixel, pixel_to_norm
from toco.core.types import Locator, TocoValidationError
from toco.devices.base import DeviceDriver
from toco.models.gateway import DECISION1_INPUT_PRICE_PER_MILLION, DecisionClient
from toco.storage.media import MediaStore
from toco.tools.locate import LocatorRegistry, _parse_choice, _parse_noul, img_part, overview_with_roi, resolution_scale
from toco.tools.recorder import RunRecorder

MoveAxis = Literal["horizontal", "vertical", "free", "steer"]
AdvanceDirection = Literal["auto", "right", "left", "up", "down"]
VisualMode = Literal["horizontal", "vertical", "rotation", "scale", "level", "custom"]
Direction8 = Literal["up", "up_right", "right", "down_right", "down", "down_left", "left", "up_left"]

DIRECTION_VECTORS: dict[str, tuple[float, float]] = {
    "up": (0.0, -1.0),
    "up_right": (0.70710678, -0.70710678),
    "right": (1.0, 0.0),
    "down_right": (0.70710678, 0.70710678),
    "down": (0.0, 1.0),
    "down_left": (-0.70710678, 0.70710678),
    "left": (-1.0, 0.0),
    "up_left": (-0.70710678, -0.70710678),
}


def compute_directional_target_px(
    cur_x_px: int,
    cur_y_px: int,
    image_size: tuple[int, int],
    *,
    direction: str,
    distance_px: float | None = None,
    distance_norm: float | None = None,
) -> tuple[int, int]:
    """Compute clamped destination pixel moving from `(cur_x_px, cur_y_px)` along one of 8 compass directions."""
    vec = DIRECTION_VECTORS.get(direction.strip().lower())
    if vec is None:
        raise TocoValidationError(
            f"Unsupported direction {direction!r}; expected one of {list(DIRECTION_VECTORS.keys())}"
        )
    w, h = image_size
    vx, vy = vec
    if distance_px is not None:
        dx_px = vx * float(distance_px)
        dy_px = vy * float(distance_px)
    else:
        # Isotropic distance relative to screen short edge (1000 = 1.0 * min(w, h))
        # so horizontal, vertical, and 45-degree diagonal steps cover identical physical distance.
        d_norm = float(distance_norm if distance_norm is not None else 80.0)
        step = (d_norm / 1000.0) * float(min(w, h))
        dx_px = vx * step
        dy_px = vy * step
    nx = max(0, min(w - 1, round(cur_x_px + dx_px)))
    ny = max(0, min(h - 1, round(cur_y_px + dy_px)))
    return nx, ny


def compute_toward_target_px(
    cur_x_px: int,
    cur_y_px: int,
    goal_x_px: int,
    goal_y_px: int,
    image_size: tuple[int, int],
    *,
    distance_px: float | None = None,
    distance_norm: float | None = None,
) -> tuple[int, int]:
    """Advance from `(cur_x_px, cur_y_px)` straight toward `(goal_x_px, goal_y_px)` by a bounded step (never overshoots)."""
    w, h = image_size
    dx = float(goal_x_px - cur_x_px)
    dy = float(goal_y_px - cur_y_px)
    dist = math.hypot(dx, dy)
    if dist < 1.0:
        return goal_x_px, goal_y_px
    if distance_px is not None:
        step = max(0.0, float(distance_px))
    else:
        d_norm = max(0.0, float(distance_norm if distance_norm is not None else 100.0))
        step = (d_norm / 1000.0) * float(min(w, h))
    if step >= dist:
        return max(0, min(w - 1, int(goal_x_px))), max(0, min(h - 1, int(goal_y_px)))
    ratio = step / dist
    nx = max(0, min(w - 1, round(cur_x_px + dx * ratio)))
    ny = max(0, min(h - 1, round(cur_y_px + dy * ratio)))
    return nx, ny

VISUAL_MODE_PRESETS: dict[str, tuple[str, str, str]] = {
    # mode -> (neg_desc, aligned_desc, pos_desc)
    "horizontal": (
        "可移动游标/指示物在目标位置左侧",
        "可移动游标/指示物已经与目标位置精准水平重合（在容差带内）",
        "可移动游标/指示物在目标位置右侧",
    ),
    "vertical": (
        "可移动游标/指示物在目标位置上方",
        "可移动游标/指示物已经与目标位置精准垂直重合（在容差带内）",
        "可移动游标/指示物在目标位置下方",
    ),
    "rotation": (
        "旋转对象呈「左低右高」逆时针倾斜（左端在绿色水平目标线下方、右端在上方）",
        "旋转对象已经完全水平校平，与绿色水平目标线重合（几乎无肉眼可见夹角）",
        "旋转对象呈「左高右低」顺时针倾斜（左端在绿色水平目标线上方、右端在下方）",
    ),
    "scale": (
        "当前对象尺寸比目标参考框偏小",
        "当前对象尺寸已经与目标参考框大小完全重合",
        "当前对象尺寸比目标参考框偏大",
    ),
    "level": (
        "当前液位/数值高度低于目标刻度线",
        "当前液位/数值高度已经精准对齐目标刻度线",
        "当前液位/数值高度高于目标刻度线",
    ),
}


def _crop_watch_image(image: Image.Image, watch_box_norm: list[float] | None, *, min_long_edge: int = 960) -> Image.Image:
    if watch_box_norm is None:
        return image
    box_px = norm_box_to_pixel(watch_box_norm, image.size)
    crop = image.crop(tuple(box_px))
    longest = max(crop.size)
    if longest < min_long_edge:
        scale = float(min_long_edge) / float(max(1, longest))
        crop = crop.resize(
            (max(1, round(crop.size[0] * scale)), max(1, round(crop.size[1] * scale))),
            Image.Resampling.LANCZOS,
        )
    return crop


@dataclass
class AlignmentJudgment:
    api_ok: bool
    relation: str | None  # far_neg | slight_neg | aligned | slight_pos | far_pos
    confidence: float | None
    done_score: float | None
    input_tokens: int
    latency_ms: float
    cost_usd: float
    probabilities: dict[str, float] = field(default_factory=dict)


def resolve_5way_relation(
    probs: dict[str, Any],
    fallback_rel: str | None,
    fallback_conf: float | None,
) -> tuple[str | None, float | None]:
    """Decode a 5-way ordinal classifier via 3-group side aggregation (neg vs aligned vs pos).

    Prevents split probability mass between `far_neg` and `slight_neg` (e.g. 0.27 + 0.27 = 0.54)
    from losing a naive 5-way argmax to a single smaller opposite-side bucket (`slight_pos` = 0.28).
    """
    valid_keys = ("far_neg", "slight_neg", "aligned", "slight_pos", "far_pos")
    if not probs or not any(k in probs for k in valid_keys):
        return fallback_rel, fallback_conf
    p_far_neg = float(probs.get("far_neg", 0.0) or 0.0)
    p_slight_neg = float(probs.get("slight_neg", 0.0) or 0.0)
    p_aligned = float(probs.get("aligned", 0.0) or 0.0)
    p_slight_pos = float(probs.get("slight_pos", 0.0) or 0.0)
    p_far_pos = float(probs.get("far_pos", 0.0) or 0.0)

    p_neg = p_far_neg + p_slight_neg
    p_pos = p_far_pos + p_slight_pos
    if (p_neg + p_aligned + p_pos) <= 0.0:
        return fallback_rel, fallback_conf

    if p_aligned >= p_neg and p_aligned >= p_pos:
        return "aligned", round(p_aligned, 4)
    if p_neg >= p_pos:
        return ("far_neg" if p_far_neg >= p_slight_neg else "slight_neg"), round(p_neg, 4)
    return ("far_pos" if p_far_pos >= p_slight_pos else "slight_pos"), round(p_pos, 4)


def judge_1d_alignment(
    client: DecisionClient,
    image: Image.Image,
    *,
    goal: str,
    axis: Literal["horizontal", "vertical"] = "horizontal",
    watch_box_norm: list[float] | None = None,
    model: str = "gemini-decision-1",
    recorder: RunRecorder | None = None,
) -> AlignmentJudgment:
    """Ask Decision-1 whether the moving indicator is before, aligned with, or past the target.

    When `watch_box_norm` is provided, sends a paired 2-image view:
    [low-res full-screen overview with red ROI, high-res upscaled crop of the watch region]
    for sub-10px visual precision on compact UI widgets.
    """
    if axis == "horizontal":
        criteria = {
            "far_neg": "可移动游标/指示物明显在目标位置左侧，距离目标还较远，需要继续大幅向右拖动。",
            "slight_neg": "可移动游标/指示物略微在目标位置左侧，接近目标但尚未完全对准，需要向右小幅微调。",
            "aligned": "可移动游标/指示物已经与目标位置精准对齐（重合或在目标高亮容差带内），无需继续移动。",
            "slight_pos": "可移动游标/指示物略微超过目标到了右侧，需要向左小幅回调。",
            "far_pos": "可移动游标/指示物明显超过目标在右侧较远处，需要大幅向左回调。",
        }
        axis_desc = "水平方向（左/右）"
    else:
        criteria = {
            "far_neg": "可移动游标/指示物明显在目标位置上方，距离还较远，需要继续大幅向下拖动。",
            "slight_neg": "可移动游标/指示物略微在目标位置上方，接近目标但尚未对准，需要向下小幅微调。",
            "aligned": "可移动游标/指示物已经与目标位置精准对齐（重合或在目标容差带内），无需继续移动。",
            "slight_pos": "可移动游标/指示物略微超过目标到了下方，需要向上小幅回调。",
            "far_pos": "可移动游标/指示物明显超过目标在下方较远处，需要大幅向上回调。",
        }
        axis_desc = "垂直方向（上/下）"

    if watch_box_norm is not None:
        box_px = norm_box_to_pixel(watch_box_norm, image.size)
        crop = image.crop(tuple(box_px))
        longest = max(crop.size)
        if longest < 960:
            scale = 960.0 / float(max(1, longest))
            crop = crop.resize(
                (max(1, round(crop.size[0] * scale)), max(1, round(crop.size[1] * scale))),
                Image.Resampling.LANCZOS,
            )
        ov = overview_with_roi(image, box_px)
        input_blocks: list[dict[str, Any]] = [
            {"type": "text", "text": "【图1（全屏参考）】亮红框标出正在精密对齐的目标控件区域："},
            img_part(ov, "low"),
            {"type": "text", "text": "【图2（红框区域高清放大）】请严格以图2中的像素对齐为准判断游标相对目标的偏差："},
            img_part(crop, "high"),
        ]
        view_hint = "请结合图1上下文，严格观察图2放大画面中"
    else:
        input_blocks = [img_part(image, "high")]
        view_hint = "请仔细观察截图中"

    questions = {
        "relation": {
            "type": "choice",
            "instructions": (
                f"当前正在持续按住并拖动滑块完成目标：{goal}。"
                f"{view_hint}可移动游标/指示物与最终目标位置在{axis_desc}上的相对偏差"
                "（注意严格区分真正的目标标记与干扰/参考标记，不要被干扰标记误导），"
                "判断当前偏差状态。"
            ),
            "criteria": criteria,
        },
        "done": {
            "type": "noul",
            "instructions": f"任务：{goal}。根据当前画面，可移动游标/指示物是否已经与目标精准对齐、可以停止拖动？",
        },
    }
    payload = {
        "model": model,
        "input": input_blocks,
        "questions": questions,
    }
    res = client.create_decision(payload)
    api_ok = bool(res.get("api_ok"))
    in_tok = int((res.get("response") or {}).get("usage", {}).get("total_input_tokens", 0)) if api_ok else 0
    lat = float(res.get("latency_ms", 0.0))
    cost = in_tok * DECISION1_INPUT_PRICE_PER_MILLION / 1_000_000.0
    if recorder is not None:
        recorder.record_model_call(
            model=model,
            endpoint="/v1beta/decisions",
            input_tokens=in_tok,
            output_tokens=0,
            latency_ms=lat,
            cost_usd=cost,
            api_ok=api_ok,
            http_status=res.get("http_status"),
        )
    ans = (res.get("response") or {}).get("answers", {}) if api_ok else {}
    raw_rel, raw_conf = _parse_choice(ans, "relation", set(criteria.keys()))
    done_val, _ = _parse_noul(ans, "done")
    probs = ((ans.get("relation") or {}).get("probabilities")) or {}
    rel, rel_conf = resolve_5way_relation(probs, raw_rel, raw_conf)
    return AlignmentJudgment(
        api_ok=api_ok,
        relation=rel,
        confidence=rel_conf,
        done_score=done_val,
        input_tokens=in_tok,
        latency_ms=lat,
        cost_usd=cost,
        probabilities={str(k): round(float(v), 4) for k, v in probs.items()},
    )


def compute_damped_step(
    relation: str,
    *,
    last_sign: int,
    base_far_step: float,
    base_slight_step: float,
    min_step: float,
    damping_scale: float,
) -> tuple[int, float, float]:
    """Compute signed delta step and updated damping scale with overshoot-halving convergence.

    Returns (sign, signed_delta_norm, next_damping_scale).
    - `far_neg` / `slight_neg` -> sign = +1 (move right / down)
    - `far_pos` / `slight_pos` -> sign = -1 (move left / up)
    - `aligned` -> sign = 0, delta = 0
    """
    if relation == "aligned":
        return 0, 0.0, damping_scale

    sign = 1 if relation.endswith("_neg") else -1
    next_scale = damping_scale
    if last_sign != 0 and sign != last_sign:
        # Direction reversed (overshoot!) -> damp step aggressively for guaranteed bisection convergence
        next_scale = max(0.15, damping_scale * 0.5)

    if relation.startswith("far_"):
        raw = base_far_step * next_scale
    else:
        raw = base_slight_step * next_scale

    mag = max(min_step, raw)
    return sign, sign * mag, next_scale


def compute_1d_next_target(
    relation: str,
    *,
    cur_pos: float,
    lo_bound: float | None,
    hi_bound: float | None,
    base_far_step: float,
    base_slight_step: float,
    min_step: float,
    bracket_tol: float = 16.0,
) -> tuple[float | None, float | None, float | None, bool]:
    """Compute next 1D normalized finger position using bracket-bisection convergence.

    Returns (next_pos, new_lo, new_hi, bracket_converged).
    - Before bracketing both sides: marches with `base_far_step` / `base_slight_step`.
    - Once target is bracketed between `lo_bound` and `hi_bound`:
      - Pure binary-search midpoint `(lo + hi) / 2` cuts uncertainty in half every step,
        completely immune to arbitrary non-linear gain curves (quad / S-curve / log).
      - When `hi - lo <= bracket_tol`, moves to midpoint and signals `bracket_converged=True`,
        eliminating ping-pong oscillation near the target.
    """
    if relation == "aligned":
        return cur_pos, lo_bound, hi_bound, True

    is_neg = relation.endswith("_neg")
    new_lo = max(lo_bound, cur_pos) if (is_neg and lo_bound is not None) else (cur_pos if is_neg else lo_bound)
    new_hi = min(hi_bound, cur_pos) if ((not is_neg) and hi_bound is not None) else (cur_pos if not is_neg else hi_bound)

    # Guard against noisy contradictory bounds (reset stale opposite bound if inverted)
    if new_lo is not None and new_hi is not None and new_lo >= new_hi:
        if is_neg:
            new_hi = None
        else:
            new_lo = None

    if new_lo is not None and new_hi is not None:
        span = new_hi - new_lo
        mid = (new_lo + new_hi) / 2.0
        if span <= bracket_tol:
            return mid, new_lo, new_hi, True
        return mid, new_lo, new_hi, False

    sign = 1.0 if is_neg else -1.0
    step = max(min_step, base_far_step if relation.startswith("far_") else base_slight_step)
    next_pos = max(0.0, min(1000.0, cur_pos + sign * step))
    return next_pos, new_lo, new_hi, False


def run_move_until_1d(
    *,
    driver: DeviceDriver,
    client: DecisionClient,
    media: MediaStore,
    recorder: RunRecorder,
    touch_id: str,
    goal: str,
    axis: Literal["horizontal", "vertical"],
    watch_box_norm: list[float] | None = None,
    step_norm: float = 140.0,
    slight_step_norm: float = 42.0,
    min_step_norm: float = 10.0,
    bracket_tol_norm: float = 14.0,
    max_iters: int = 10,
    wait_after_move_s: float = 0.25,
    model: str = "gemini-decision-1",
) -> dict[str, Any]:
    """Closed-loop 1D visual alignment loop with bracket-bisection convergence."""
    max_iters = max(1, min(20, int(max_iters)))
    lo_bound: float | None = None
    hi_bound: float | None = None
    total_cost = 0.0
    total_tokens = 0
    history: list[dict[str, Any]] = []
    converged = False
    converged_reason: str | None = None
    last_media_id: str | None = None
    last_path: str | None = None

    for it in range(1, max_iters + 1):
        img = driver.screenshot()
        mid, mpath, _ = media.save_image(img, tag=f"mu_it{it}")
        last_media_id = mid
        last_path = str(mpath)
        w, h = img.size

        with recorder.span(
            kind="substep",
            name=f"move_until.iter_{it}",
            input_data={"axis": axis, "lo_bound": lo_bound, "hi_bound": hi_bound},
        ) as sp:
            judge = judge_1d_alignment(
                client,
                img,
                goal=goal,
                axis=axis,
                watch_box_norm=watch_box_norm,
                model=model,
                recorder=recorder,
            )
            total_cost += judge.cost_usd
            total_tokens += judge.input_tokens

            if not judge.api_ok or judge.relation is None:
                sp.status = "error"
                sp.summary = f"Iter {it}: Decision-1 alignment check failed"
                sp.output = {"api_ok": judge.api_ok, "relation": judge.relation}
                sp.artifacts = {"screenshot_id": mid}
                history.append({"iter": it, "error": "alignment_api_failed", "media_id": mid})
                break

            is_aligned = judge.relation == "aligned" or (
                judge.done_score is not None and judge.done_score >= 0.75 and judge.relation.startswith("slight_")
            )
            if is_aligned:
                converged = True
                converged_reason = "decision1_aligned"
                sp.status = "ok"
                sp.summary = f"Iter {it}: ALIGNED (rel={judge.relation}, done={judge.done_score})"
                sp.output = {
                    "relation": judge.relation,
                    "done_score": judge.done_score,
                    "probabilities": judge.probabilities,
                    "converged": True,
                }
                sp.artifacts = {"screenshot_id": mid}
                history.append(
                    {
                        "iter": it,
                        "relation": judge.relation,
                        "done_score": judge.done_score,
                        "delta_norm": 0.0,
                        "media_id": mid,
                    }
                )
                break

            cur = driver.active_touch()
            if cur is None:
                sp.status = "error"
                sp.summary = f"Iter {it}: touch stream expired before move"
                break
            cur_nx, cur_ny = pixel_to_norm(cur["x_px"], cur["y_px"], (w, h))
            cur_pos = cur_nx if axis == "horizontal" else cur_ny

            next_pos, lo_bound, hi_bound, bracket_done = compute_1d_next_target(
                judge.relation,
                cur_pos=cur_pos,
                lo_bound=lo_bound,
                hi_bound=hi_bound,
                base_far_step=step_norm,
                base_slight_step=slight_step_norm,
                min_step=min_step_norm,
                bracket_tol=bracket_tol_norm,
            )
            assert next_pos is not None
            delta_norm = next_pos - cur_pos

            if axis == "horizontal":
                next_nx, next_ny = next_pos, cur_ny
            else:
                next_nx, next_ny = cur_nx, next_pos

            if abs(delta_norm) >= 1.0:
                nx_px, ny_px = norm_to_pixel(next_nx, next_ny, (w, h))
                driver.touch_move(touch_id, nx_px, ny_px, steps=3, step_delay_ms=20)
                if wait_after_move_s > 0:
                    time.sleep(min(float(wait_after_move_s), 2.0))

            sp.status = "ok"
            bracket_str = (
                f"[{lo_bound:.1f}, {hi_bound:.1f}]"
                if (lo_bound is not None and hi_bound is not None)
                else "unbracketed"
            )
            sp.summary = (
                f"Iter {it}: {judge.relation} (done={judge.done_score}) -> "
                f"delta={delta_norm:+.1f} -> [{next_nx:.1f}, {next_ny:.1f}] bracket={bracket_str}"
                + (" [CONVERGED]" if bracket_done else "")
            )
            sp.output = {
                "relation": judge.relation,
                "done_score": judge.done_score,
                "probabilities": judge.probabilities,
                "delta_norm": round(delta_norm, 1),
                "next_norm": [round(next_nx, 1), round(next_ny, 1)],
                "lo_bound": round(lo_bound, 1) if lo_bound is not None else None,
                "hi_bound": round(hi_bound, 1) if hi_bound is not None else None,
                "bracket_converged": bracket_done,
            }
            sp.artifacts = {"screenshot_id": mid}
            history.append(
                {
                    "iter": it,
                    "relation": judge.relation,
                    "done_score": judge.done_score,
                    "delta_norm": round(delta_norm, 1),
                    "next_norm": [round(next_nx, 1), round(next_ny, 1)],
                    "bracket_converged": bracket_done,
                    "media_id": mid,
                }
            )
            if bracket_done:
                converged = True
                converged_reason = "bracket_midpoint_converged"
                break

    # Capture fresh post-move screenshot so caller sees exact final converged state
    if converged_reason == "bracket_midpoint_converged" or not converged:
        img = driver.screenshot()
        last_media_id, mpath, _ = media.save_image(img, tag="mu_final")
        last_path = str(mpath)

    return {
        "converged": converged,
        "converged_reason": converged_reason,
        "axis": axis,
        "iterations": len(history),
        "total_tokens": total_tokens,
        "total_cost_usd": round(total_cost, 6),
        "history": history,
        "last_media_id": last_media_id,
        "last_path": last_path,
    }


def probe_advance_direction(
    client: DecisionClient,
    before_image: Image.Image,
    after_image: Image.Image,
    *,
    goal: str,
    watch_box_norm: list[float] | None = None,
    model: str = "gemini-decision-1",
    recorder: RunRecorder | None = None,
) -> dict[str, Any]:
    """Compare before/after probe frames to decide whether the probed finger direction moves closer or farther."""
    img1 = _crop_watch_image(before_image, watch_box_norm, min_long_edge=800)
    img2 = _crop_watch_image(after_image, watch_box_norm, min_long_edge=800)
    criteria = {
        "closer_or_reached": "与图1相比，图2中的变化明显更靠近目标（或已经达到/刚好跨过目标），说明刚才拖动方向正确。",
        "farther": "与图1相比，图2中的变化明显背离目标、离目标更远了（例如歪斜/偏差变得更大），说明刚才拖动方向反了。",
        "unchanged": "图2与图1几乎没有可辨识的视觉变化。",
    }
    payload = {
        "model": model,
        "input": [
            {"type": "text", "text": "【图1（试探拖动前）】拖动前的初始画面："},
            img_part(img1, "medium"),
            {"type": "text", "text": "【图2（试探拖动后）】朝某个方向拖动一小步后的画面："},
            img_part(img2, "medium"),
        ],
        "questions": {
            "probe_effect": {
                "type": "choice",
                "instructions": (
                    f"目标：{goal}。请对比图1（拖动前）与图2（拖动后），判断刚才那一小步拖动让目标对象的状态是"
                    "更靠近目标了（含到达/跨过目标），还是走反了离目标更远了？"
                ),
                "criteria": criteria,
            }
        },
    }
    res = client.create_decision(payload)
    api_ok = bool(res.get("api_ok"))
    in_tok = int((res.get("response") or {}).get("usage", {}).get("total_input_tokens", 0)) if api_ok else 0
    lat = float(res.get("latency_ms", 0.0))
    cost = in_tok * DECISION1_INPUT_PRICE_PER_MILLION / 1_000_000.0
    if recorder is not None:
        recorder.record_model_call(
            model=model,
            endpoint="/v1beta/decisions",
            input_tokens=in_tok,
            output_tokens=0,
            latency_ms=lat,
            cost_usd=cost,
            api_ok=api_ok,
            http_status=res.get("http_status"),
        )
    ans = (res.get("response") or {}).get("answers", {}) if api_ok else {}
    effect, conf = _parse_choice(ans, "probe_effect", set(criteria.keys()))
    probs = ((ans.get("probe_effect") or {}).get("probabilities")) or {}
    return {
        "api_ok": api_ok,
        "effect": effect,
        "confidence": conf,
        "probabilities": {str(k): round(float(v), 4) for k, v in probs.items()},
        "input_tokens": in_tok,
        "cost_usd": cost,
    }


def judge_observable_state(
    client: DecisionClient,
    image: Image.Image,
    *,
    goal: str,
    visual_mode: VisualMode = "horizontal",
    under_condition: str | None = None,
    aligned_condition: str | None = None,
    over_condition: str | None = None,
    neg_label: str | None = None,
    pos_label: str | None = None,
    watch_box_norm: list[float] | None = None,
    model: str = "gemini-decision-1",
    recorder: RunRecorder | None = None,
) -> AlignmentJudgment:
    """Single-frame concrete visual observable classifier (far_neg / slight_neg / aligned / slight_pos / far_pos).

    Prioritizes free-form natural language criteria written by the upper planner
    (`under_condition`, `aligned_condition`, `over_condition`), falling back to lightweight
    presets only when omitted.
    """
    preset_neg, preset_aligned, preset_pos = VISUAL_MODE_PRESETS.get(
        visual_mode,
        VISUAL_MODE_PRESETS["horizontal"],
    )
    neg_desc = (
        under_condition.strip()
        if (under_condition and under_condition.strip())
        else (neg_label.strip() if (neg_label and neg_label.strip()) else preset_neg)
    )
    aligned_desc = (
        aligned_condition.strip()
        if (aligned_condition and aligned_condition.strip())
        else preset_aligned
    )
    pos_desc = (
        over_condition.strip()
        if (over_condition and over_condition.strip())
        else (pos_label.strip() if (pos_label and pos_label.strip()) else preset_pos)
    )

    criteria = {
        "far_neg": f"明显处于「{neg_desc}」状态，偏差很大。",
        "slight_neg": f"略微处于「{neg_desc}」状态，接近对齐但仍有一点偏差。",
        "aligned": f"{aligned_desc}，无需再继续拖动。",
        "slight_pos": f"略微处于「{pos_desc}」状态，接近对齐但仍有一点偏差。",
        "far_pos": f"明显处于「{pos_desc}」状态，偏差很大。",
    }

    if watch_box_norm is not None:
        box_px = norm_box_to_pixel(watch_box_norm, image.size)
        crop = _crop_watch_image(image, watch_box_norm, min_long_edge=960)
        ov = overview_with_roi(image, box_px)
        input_blocks: list[dict[str, Any]] = [
            {"type": "text", "text": "【图1（全屏参考）】亮红框标出正在校准的目标控件区域："},
            img_part(ov, "low"),
            {"type": "text", "text": "【图2（红框区域高清放大）】请严格观察图2中的实时画面状态："},
            img_part(crop, "high"),
        ]
        view_hint = "请严格观察图2高清放大画面中的当前状态"
    else:
        input_blocks = [img_part(image, "high")]
        view_hint = "请仔细观察当前画面中的实时状态"

    payload = {
        "model": model,
        "input": input_blocks,
        "questions": {
            "relation": {
                "type": "choice",
                "instructions": (
                    f"目标：{goal}。{view_hint}（注意严格忽略画面中的干扰/参考辅助标记），"
                    "客观判断当前属于哪一类状态？"
                ),
                "criteria": criteria,
            },
            "done": {
                "type": "noul",
                "instructions": f"目标：{goal}。根据当前画面，目标是否已经精准对齐/校平、可以停止拖动？",
            },
        },
    }
    res = client.create_decision(payload)
    api_ok = bool(res.get("api_ok"))
    in_tok = int((res.get("response") or {}).get("usage", {}).get("total_input_tokens", 0)) if api_ok else 0
    lat = float(res.get("latency_ms", 0.0))
    cost = in_tok * DECISION1_INPUT_PRICE_PER_MILLION / 1_000_000.0
    if recorder is not None:
        recorder.record_model_call(
            model=model,
            endpoint="/v1beta/decisions",
            input_tokens=in_tok,
            output_tokens=0,
            latency_ms=lat,
            cost_usd=cost,
            api_ok=api_ok,
            http_status=res.get("http_status"),
        )
    ans = (res.get("response") or {}).get("answers", {}) if api_ok else {}
    raw_rel, raw_conf = _parse_choice(ans, "relation", set(criteria.keys()))
    done_val, _ = _parse_noul(ans, "done")
    probs = ((ans.get("relation") or {}).get("probabilities")) or {}
    rel, rel_conf = resolve_5way_relation(probs, raw_rel, raw_conf)
    return AlignmentJudgment(
        api_ok=api_ok,
        relation=rel,
        confidence=rel_conf,
        done_score=done_val,
        input_tokens=in_tok,
        latency_ms=lat,
        cost_usd=cost,
        probabilities={str(k): round(float(v), 4) for k, v in probs.items()},
    )


def resolve_coupling_sign(
    state0_relation: str,
    probe_dir_sign: float,
    probe_effect: str | None,
) -> float:
    """Solve physical coupling sign `coupling ∈ {+1, -1}` such that `finger_sign = state_sign * coupling`.

    - `state_sign = +1` when state is `*_neg`, `-1` when `*_pos`.
    - If moving finger along `probe_dir_sign` moved CLOSER to goal, then `state0_sign * coupling == probe_dir_sign`.
    - If moving finger along `probe_dir_sign` moved FARTHER from goal, then `state0_sign * coupling == -probe_dir_sign`.
    """
    s0 = 1.0 if state0_relation.endswith("_neg") else -1.0
    if probe_effect == "farther":
        return -s0 * probe_dir_sign
    return s0 * probe_dir_sign


def run_move_until_progress(
    *,
    driver: DeviceDriver,
    client: DecisionClient,
    media: MediaStore,
    recorder: RunRecorder,
    touch_id: str,
    goal: str,
    axis: Literal["horizontal", "vertical"],
    advance_direction: AdvanceDirection = "auto",
    visual_mode: VisualMode | None = None,
    under_condition: str | None = None,
    aligned_condition: str | None = None,
    over_condition: str | None = None,
    neg_label: str | None = None,
    pos_label: str | None = None,
    watch_box_norm: list[float] | None = None,
    step_norm: float = 125.0,
    slight_step_norm: float = 38.0,
    min_step_norm: float = 8.0,
    bracket_tol_norm: float = 12.0,
    probe_step_norm: float = 75.0,
    max_iters: int = 11,
    wait_after_move_s: float = 0.25,
    model: str = "gemini-decision-1",
) -> dict[str, Any]:
    """Cross-modal 1D closed-loop controller: concrete single-frame visual observable + auto-coupling probe + bracket bisection."""
    max_iters = max(1, min(20, int(max_iters)))
    has_custom_conditions = any(
        bool(x and x.strip()) for x in (under_condition, aligned_condition, over_condition, neg_label, pos_label)
    )
    eff_visual_mode: VisualMode = visual_mode or (
        "custom" if has_custom_conditions else ("horizontal" if axis == "horizontal" else "vertical")
    )
    if advance_direction in ("right", "left"):
        axis = "horizontal"
    elif advance_direction in ("down", "up"):
        axis = "vertical"

    total_cost = 0.0
    total_tokens = 0
    history: list[dict[str, Any]] = []

    img0 = driver.screenshot()
    img0_id, img0_path, _ = media.save_image(img0, tag="mu_prog_start")
    w, h = img0.size
    cur = driver.active_touch()
    if cur is None:
        return {
            "converged": False,
            "converged_reason": "touch_expired",
            "axis": axis,
            "visual_mode": eff_visual_mode,
            "resolved_direction": advance_direction,
            "iterations": 0,
            "total_tokens": 0,
            "total_cost_usd": 0.0,
            "history": [],
            "last_media_id": img0_id,
            "last_path": str(img0_path),
        }

    cur_nx, cur_ny = pixel_to_norm(cur["x_px"], cur["y_px"], (w, h))
    pos0 = cur_nx if axis == "horizontal" else cur_ny

    # Step 0: Observe initial concrete visual state (`neg` / `aligned` / `pos`)
    with recorder.span(
        kind="substep",
        name="move_until.initial_state",
        input_data={"visual_mode": eff_visual_mode, "pos0": round(pos0, 1)},
    ) as sp0:
        j0 = judge_observable_state(
            client,
            img0,
            goal=goal,
            visual_mode=eff_visual_mode,
            under_condition=under_condition,
            aligned_condition=aligned_condition,
            over_condition=over_condition,
            neg_label=neg_label,
            pos_label=pos_label,
            watch_box_norm=watch_box_norm,
            model=model,
            recorder=recorder,
        )
        total_cost += j0.cost_usd
        total_tokens += j0.input_tokens
        sp0.status = "ok" if j0.api_ok else "error"
        sp0.summary = f"Initial state ({eff_visual_mode}): {j0.relation} (done={j0.done_score})"
        sp0.output = {"relation": j0.relation, "done_score": j0.done_score, "probabilities": j0.probabilities}
        sp0.artifacts = {"screenshot_id": img0_id}

    if j0.relation == "aligned" or (j0.done_score is not None and j0.done_score >= 0.80):
        return {
            "converged": True,
            "converged_reason": "already_aligned",
            "axis": axis,
            "visual_mode": eff_visual_mode,
            "resolved_direction": "none",
            "coupling": 1.0,
            "probe": None,
            "iterations": 0,
            "total_tokens": total_tokens,
            "total_cost_usd": round(total_cost, 6),
            "history": [],
            "last_media_id": img0_id,
            "last_path": str(img0_path),
        }

    # Resolve physical coupling sign `coupling ∈ {+1, -1}` so `finger_sign = state_sign * coupling`
    lo_s: float | None = None
    hi_s: float | None = None
    probe_info: dict[str, Any] | None = None
    prefetched_iter1: tuple[Image.Image, str, str, AlignmentJudgment] | None = None
    state0_rel = j0.relation or "far_neg"
    s0_sign = 1.0 if state0_rel.endswith("_neg") else -1.0

    if advance_direction == "auto":
        probe_dir = -1.0 if pos0 > 820.0 else 1.0
        probe_pos = max(0.0, min(1000.0, pos0 + probe_dir * probe_step_norm))
        pnx, pny = (probe_pos, cur_ny) if axis == "horizontal" else (cur_nx, probe_pos)
        p_px, p_py = norm_to_pixel(pnx, pny, (w, h))

        with recorder.span(
            kind="substep",
            name="move_until.auto_direction_probe",
            input_data={"state0": state0_rel, "pos0": round(pos0, 1), "probe_pos": round(probe_pos, 1)},
        ) as sp:
            driver.touch_move(touch_id, p_px, p_py, steps=3, step_delay_ms=20)
            if wait_after_move_s > 0:
                time.sleep(min(float(wait_after_move_s), 2.0))
            after_probe_img = driver.screenshot()
            after_probe_id, after_probe_path, _ = media.save_image(after_probe_img, tag="mu_probe")
            pr = probe_advance_direction(
                client,
                img0,
                after_probe_img,
                goal=goal,
                watch_box_norm=watch_box_norm,
                model=model,
                recorder=recorder,
            )
            total_cost += pr["cost_usd"]
            total_tokens += pr["input_tokens"]

            # Classify post-probe frame once; reuse directly as Iter 1 to save latency/cost.
            # Crucially, when probe moved `farther`, the post-probe frame is strictly more extreme on
            # the SAME side as pos0 (higher visual SNR), so anchoring `coupling` on `j_probe` prevents
            # a borderline initial frame from locking the wrong physical sign!
            j_probe = judge_observable_state(
                client,
                after_probe_img,
                goal=goal,
                visual_mode=eff_visual_mode,
                under_condition=under_condition,
                aligned_condition=aligned_condition,
                over_condition=over_condition,
                neg_label=neg_label,
                pos_label=pos_label,
                watch_box_norm=watch_box_norm,
                model=model,
                recorder=recorder,
            )
            total_cost += j_probe.cost_usd
            total_tokens += j_probe.input_tokens
            prefetched_iter1 = (after_probe_img, after_probe_id, str(after_probe_path), j_probe)

            anchor_rel = state0_rel
            if (
                pr["effect"] == "farther"
                and j_probe.api_ok
                and j_probe.relation in ("far_neg", "slight_neg", "slight_pos", "far_pos")
            ):
                anchor_rel = j_probe.relation
            s0_sign = 1.0 if anchor_rel.endswith("_neg") else -1.0
            coupling = resolve_coupling_sign(anchor_rel, probe_dir, pr["effect"])
            initial_finger_dir = s0_sign * coupling
            flipped = initial_finger_dir != probe_dir

            # Seed known bound in signed progress coordinate `s = coupling * pos`
            # (where `*_neg` needs `+s` and `*_pos` needs `-s`)
            if s0_sign > 0:
                lo_s = coupling * (probe_pos if flipped else pos0)
            else:
                hi_s = coupling * (probe_pos if flipped else pos0)

            resolved_name = (
                ("right" if initial_finger_dir > 0 else "left")
                if axis == "horizontal"
                else ("down" if initial_finger_dir > 0 else "up")
            )
            probe_info = {
                "state0": state0_rel,
                "anchor_state": anchor_rel,
                "effect": pr["effect"],
                "flipped": flipped,
                "coupling": coupling,
                "resolved_direction": resolved_name,
                "probabilities": pr["probabilities"],
                "probe_media_id": after_probe_id,
            }
            sp.status = "ok" if pr["api_ok"] else "error"
            sp.summary = f"Auto-probe ({anchor_rel}): {pr['effect']} -> dir={resolved_name} (coupling={coupling:+.0f}, flipped={flipped})"
            sp.output = probe_info
            sp.artifacts = {"before_probe_id": img0_id, "after_probe_id": after_probe_id}
    else:
        explicit_dir = 1.0 if advance_direction in ("right", "down") else -1.0
        coupling = s0_sign * explicit_dir
        resolved_name = advance_direction

    converged = False
    converged_reason: str | None = None
    last_media_id: str | None = img0_id
    last_path: str | None = str(img0_path)

    for it in range(1, max_iters + 1):
        if it == 1 and prefetched_iter1 is not None:
            img, mid, last_path_str, pre_judge = prefetched_iter1
            prefetched_iter1 = None
            last_media_id = mid
            last_path = last_path_str
            w, h = img.size
        else:
            img = driver.screenshot()
            mid, mpath, _ = media.save_image(img, tag=f"mu_p{it}")
            last_media_id = mid
            last_path = str(mpath)
            w, h = img.size
            pre_judge = None

        with recorder.span(
            kind="substep",
            name=f"move_until.iter_{it}",
            input_data={"axis": axis, "visual_mode": eff_visual_mode, "coupling": coupling, "lo_s": lo_s, "hi_s": hi_s},
        ) as sp:
            if pre_judge is not None:
                judge = pre_judge
            else:
                judge = judge_observable_state(
                    client,
                    img,
                    goal=goal,
                    visual_mode=eff_visual_mode,
                    under_condition=under_condition,
                    aligned_condition=aligned_condition,
                    over_condition=over_condition,
                    neg_label=neg_label,
                    pos_label=pos_label,
                    watch_box_norm=watch_box_norm,
                    model=model,
                    recorder=recorder,
                )
                total_cost += judge.cost_usd
                total_tokens += judge.input_tokens

            if not judge.api_ok or judge.relation is None:
                sp.status = "error"
                sp.summary = f"Iter {it}: observable state API failed"
                sp.artifacts = {"screenshot_id": mid}
                history.append({"iter": it, "error": "alignment_api_failed", "media_id": mid})
                break

            is_aligned = judge.relation == "aligned" or (
                judge.done_score is not None and judge.done_score >= 0.78 and judge.relation.startswith("slight_")
            )
            if is_aligned:
                converged = True
                converged_reason = "decision1_aligned"
                sp.status = "ok"
                sp.summary = f"Iter {it}: ALIGNED (rel={judge.relation}, done={judge.done_score})"
                sp.output = {
                    "relation": judge.relation,
                    "done_score": judge.done_score,
                    "probabilities": judge.probabilities,
                    "converged": True,
                }
                sp.artifacts = {"screenshot_id": mid}
                history.append(
                    {
                        "iter": it,
                        "relation": judge.relation,
                        "done_score": judge.done_score,
                        "delta_norm": 0.0,
                        "media_id": mid,
                    }
                )
                break

            cur = driver.active_touch()
            if cur is None:
                sp.status = "error"
                sp.summary = f"Iter {it}: touch stream expired"
                break
            cur_nx, cur_ny = pixel_to_norm(cur["x_px"], cur["y_px"], (w, h))
            cur_pos = cur_nx if axis == "horizontal" else cur_ny
            cur_s = coupling * cur_pos

            # In `s = coupling * pos` space: `*_neg` ALWAYS wants `+s`, `*_pos` ALWAYS wants `-s`!
            is_neg = judge.relation.endswith("_neg")
            lo_s = max(lo_s, cur_s) if (is_neg and lo_s is not None) else (cur_s if is_neg else lo_s)
            hi_s = min(hi_s, cur_s) if ((not is_neg) and hi_s is not None) else (cur_s if not is_neg else hi_s)
            if lo_s is not None and hi_s is not None and lo_s >= hi_s:
                if is_neg:
                    hi_s = None
                else:
                    lo_s = None

            bracket_done = False
            if lo_s is not None and hi_s is not None:
                span = hi_s - lo_s
                false_pinch = (
                    span <= bracket_tol_norm
                    and judge.relation.startswith("far_")
                    and judge.done_score is not None
                    and judge.done_score < 0.25
                )
                if false_pinch:
                    # Stale opposite bound caused a false pinch far from alignment -> reset opposite bound & keep searching
                    if is_neg:
                        hi_s = None
                    else:
                        lo_s = None
                    step_mag = max(min_step_norm, step_norm)
                    next_s = cur_s + (step_mag if is_neg else -step_mag)
                else:
                    next_s = (lo_s + hi_s) / 2.0
                    if span <= bracket_tol_norm:
                        bracket_done = True
            else:
                step_mag = max(min_step_norm, step_norm if judge.relation.startswith("far_") else slight_step_norm)
                next_s = cur_s + (step_mag if is_neg else -step_mag)

            next_pos = max(0.0, min(1000.0, coupling * next_s))
            delta_norm = next_pos - cur_pos
            next_nx, next_ny = (next_pos, cur_ny) if axis == "horizontal" else (cur_nx, next_pos)

            if abs(delta_norm) >= 1.0:
                nx_px, ny_px = norm_to_pixel(next_nx, next_ny, (w, h))
                driver.touch_move(touch_id, nx_px, ny_px, steps=3, step_delay_ms=20)
                if wait_after_move_s > 0:
                    time.sleep(min(float(wait_after_move_s), 2.0))

            sp.status = "ok"
            sp.summary = (
                f"Iter {it}: {judge.relation} (done={judge.done_score}) -> "
                f"delta={delta_norm:+.1f} -> [{next_nx:.1f}, {next_ny:.1f}]"
                + (" [CONVERGED]" if bracket_done else "")
            )
            sp.output = {
                "relation": judge.relation,
                "done_score": judge.done_score,
                "probabilities": judge.probabilities,
                "delta_norm": round(delta_norm, 1),
                "next_norm": [round(next_nx, 1), round(next_ny, 1)],
                "bracket_converged": bracket_done,
            }
            sp.artifacts = {"screenshot_id": mid}
            history.append(
                {
                    "iter": it,
                    "relation": judge.relation,
                    "done_score": judge.done_score,
                    "delta_norm": round(delta_norm, 1),
                    "next_norm": [round(next_nx, 1), round(next_ny, 1)],
                    "bracket_converged": bracket_done,
                    "media_id": mid,
                }
            )
            if bracket_done:
                converged = True
                converged_reason = "bracket_midpoint_converged"
                break

    if converged_reason == "bracket_midpoint_converged" or not converged:
        img = driver.screenshot()
        last_media_id, mpath, _ = media.save_image(img, tag="mu_pfinal")
        last_path = str(mpath)

    return {
        "converged": converged,
        "converged_reason": converged_reason,
        "axis": axis,
        "visual_mode": eff_visual_mode,
        "coupling": coupling,
        "resolved_direction": resolved_name,
        "probe": probe_info,
        "iterations": len(history),
        "total_tokens": total_tokens,
        "total_cost_usd": round(total_cost, 6),
        "history": history,
        "last_media_id": last_media_id,
        "last_path": last_path,
    }


def run_move_until_free(
    *,
    driver: DeviceDriver,
    locators: LocatorRegistry,
    client: DecisionClient,
    media: MediaStore,
    recorder: RunRecorder,
    touch_id: str,
    goal: str,
    target_locator: Locator | None = None,
    aligned_condition: str | None = None,
    watch_box_norm: list[float] | None = None,
    max_iters: int = 3,
    wait_after_move_s: float = 0.25,
    model: str = "gemini-decision-1",
) -> dict[str, Any]:
    """2D free-plane closed-loop move (e.g. sliding held finger into a popped-up radial menu or desktop folder)."""
    loc_spec = target_locator or Locator(kind="vision", instruction=goal)
    total_cost = 0.0
    total_tokens = 0
    history: list[dict[str, Any]] = []
    converged = False
    last_media_id: str | None = None
    last_path: str | None = None

    for it in range(1, max(1, min(6, int(max_iters))) + 1):
        img = driver.screenshot()
        mid, mpath, _ = media.save_image(img, tag=f"mu2d_it{it}")
        last_media_id = mid
        last_path = str(mpath)

        with recorder.span(kind="substep", name=f"move_until_free.iter_{it}", input_data={"goal": goal}) as sp:
            loc = locators.locate(img, loc_spec, recorder=recorder, media=media)
            total_cost += loc.cost_usd
            total_tokens += loc.input_tokens
            if not loc.found or loc.point_px is None:
                sp.status = "not_found"
                sp.summary = f"Iter {it}: target not found ({goal})"
                sp.artifacts = {"screenshot_id": mid}
                history.append({"iter": it, "found": False, "media_id": mid})
                break

            driver.touch_move(touch_id, loc.point_px[0], loc.point_px[1], steps=4, step_delay_ms=25)
            if wait_after_move_s > 0:
                time.sleep(min(float(wait_after_move_s), 2.0))

            after_img = driver.screenshot()
            after_id, after_path, _ = media.save_image(after_img, tag=f"mu2d_after_{it}")
            last_media_id = after_id
            last_path = str(after_path)

            # Confirm arrival visually via Decision-1 noul check with paired high-res ROI zoom
            # so compact highlights/hover states (e.g. folder glow, radial bubble) are crystal clear!
            eff_box = watch_box_norm
            if eff_box is None and loc.point_norm is not None:
                nx, ny = float(loc.point_norm[0]), float(loc.point_norm[1])
                eff_box = [
                    max(0.0, nx - 180.0),
                    max(0.0, ny - 150.0),
                    min(1000.0, nx + 180.0),
                    min(1000.0, ny + 150.0),
                ]
            if eff_box is not None:
                box_px = norm_box_to_pixel(eff_box, after_img.size)
                crop = _crop_watch_image(after_img, eff_box, min_long_edge=800)
                ov = overview_with_roi(after_img, box_px)
                arrive_input: list[dict[str, Any]] = [
                    {"type": "text", "text": "【图1（全屏参考）】亮红框标出目标落点区域："},
                    img_part(ov, "low"),
                    {"type": "text", "text": "【图2（目标区域高清放大）】请严格观察图2中的实时悬停/高亮状态："},
                    img_part(crop, "high"),
                ]
            else:
                arrive_input = [img_part(after_img, "high")]

            arrive_prompt = (
                f"任务：{goal}。请判断是否已经满足以下到位条件：{aligned_condition.strip()}"
                if (aligned_condition and aligned_condition.strip())
                else f"任务：{goal}。根据当前画面，手指/拖动对象是否已经准确到达并悬停在目标位置上？"
            )
            check = client.create_decision(
                {
                    "model": model,
                    "input": arrive_input,
                    "questions": {
                        "arrived": {
                            "type": "noul",
                            "instructions": arrive_prompt,
                        }
                    },
                }
            )
            api_ok = bool(check.get("api_ok"))
            in_tok = int((check.get("response") or {}).get("usage", {}).get("total_input_tokens", 0)) if api_ok else 0
            cost = in_tok * DECISION1_INPUT_PRICE_PER_MILLION / 1_000_000.0
            total_cost += cost
            total_tokens += in_tok
            if recorder is not None:
                recorder.record_model_call(
                    model=model,
                    endpoint="/v1beta/decisions",
                    input_tokens=in_tok,
                    output_tokens=0,
                    latency_ms=float(check.get("latency_ms", 0.0)),
                    cost_usd=cost,
                    api_ok=api_ok,
                    http_status=check.get("http_status"),
                )
            arrived_val, _ = _parse_noul((check.get("response") or {}).get("answers", {}), "arrived")
            converged = arrived_val is not None and arrived_val >= 0.70
            sp.status = "ok"
            sp.summary = f"Iter {it}: slid to norm={loc.point_norm}, arrived={arrived_val}"
            sp.output = {
                "point_norm": loc.point_norm,
                "point_px": loc.point_px,
                "arrived_score": arrived_val,
                "converged": converged,
            }
            sp.artifacts = {"screenshot_id": after_id, **loc.artifacts}
            history.append(
                {
                    "iter": it,
                    "point_norm": loc.point_norm,
                    "point_px": loc.point_px,
                    "arrived_score": arrived_val,
                    "media_id": after_id,
                }
            )
            if converged:
                break

    return {
        "converged": converged,
        "axis": "free",
        "iterations": len(history),
        "total_tokens": total_tokens,
        "total_cost_usd": round(total_cost, 6),
        "history": history,
        "last_media_id": last_media_id,
        "last_path": last_path,
    }


def _draw_steer_hud(
    image: Image.Image,
    *,
    cur_px: tuple[int, int],
    trail_px: list[tuple[int, int]],
    target_px: tuple[int, int] | None = None,
) -> Image.Image:
    """Overlay resolution-adaptive finger marker + past breadcrumb trail + optional target beacon."""
    out = image.convert("RGB").copy()
    draw = ImageDraw.Draw(out)
    s = resolution_scale(image.size)
    trail_w = max(2, int(round(6 * s)))
    # Past trail gives 0-thinking Decision-1 direct pixel-space memory of where the finger came from
    if len(trail_px) >= 2:
        for i in range(len(trail_px) - 1):
            draw.line((trail_px[i][0], trail_px[i][1], trail_px[i + 1][0], trail_px[i + 1][1]), fill=(56, 189, 248), width=trail_w)
    # Optional green target beacon ring
    if target_px is not None:
        tx, ty = int(target_px[0]), int(target_px[1])
        tr = max(14, int(round(42 * s)))
        tw = max(2, int(round(5 * s)))
        draw.ellipse((tx - tr, ty - tr, tx + tr, ty + tr), outline=(34, 197, 94), width=tw)
    # Vivid magenta/yellow ring at current held finger position
    cx, cy = int(cur_px[0]), int(cur_px[1])
    outer_r = max(11, int(round(32 * s)))
    inner_r = max(10, int(round(30 * s)))
    dot_r = max(3, int(round(7 * s)))
    halo_w = max(3, int(round(7 * s)))
    ring_w = max(2, int(round(4 * s)))
    draw.ellipse((cx - outer_r, cy - outer_r, cx + outer_r, cy + outer_r), outline=(255, 255, 255), width=halo_w)
    draw.ellipse((cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r), outline=(236, 72, 153), width=ring_w)
    draw.ellipse((cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r), fill=(250, 204, 21), outline=(0, 0, 0), width=1)
    return out


def run_move_until_steer(
    *,
    driver: DeviceDriver,
    locators: LocatorRegistry,
    client: DecisionClient,
    media: MediaStore,
    recorder: RunRecorder,
    touch_id: str,
    goal: str,
    steer_hint: str | None = None,
    aligned_condition: str | None = None,
    target_locator: Locator | None = None,
    step_sizes_norm: dict[str, float] | None = None,
    step_sizes_px: dict[str, int] | None = None,
    watch_box_norm: list[float] | None = None,
    max_iters: int = 12,
    wait_after_move_s: float = 0.25,
    model: str = "gemini-decision-1",
) -> dict[str, Any]:
    """2D 8-direction x 3-step-size reactive pilot driven by Decision-1 with live spatial HUD overlay."""
    max_iters = max(1, min(20, int(max_iters)))
    total_cost = 0.0
    total_tokens = 0
    history: list[dict[str, Any]] = []
    trail_px: list[tuple[int, int]] = []
    converged = False
    stop_reason: str | None = None
    last_media_id: str | None = None
    last_path: str | None = None
    target_px: tuple[int, int] | None = None

    init_img = driver.screenshot()
    w, h = init_img.size
    short_edge = float(min(w, h))
    default_steps_norm = {"large": 222.0, "medium": 120.0, "small": 48.0}
    steps_norm_map: dict[str, float] = {}
    steps_map: dict[str, int] = {}
    for k, default_n in default_steps_norm.items():
        if step_sizes_norm and k in step_sizes_norm:
            n_val = max(5.0, float(step_sizes_norm[k]))
            steps_norm_map[k] = round(n_val, 1)
            steps_map[k] = max(2, int(round((n_val / 1000.0) * short_edge)))
        elif step_sizes_px and k in step_sizes_px:
            px_val = max(2, int(step_sizes_px[k]))
            steps_map[k] = px_val
            steps_norm_map[k] = round((px_val / short_edge) * 1000.0, 1)
        else:
            steps_norm_map[k] = default_n
            steps_map[k] = max(2, int(round((default_n / 1000.0) * short_edge)))

    # Optionally resolve target once at start to paint a non-intrusive green beacon ring
    if target_locator is not None:
        loc = locators.locate(init_img, target_locator, recorder=recorder, media=media)
        total_cost += loc.cost_usd
        total_tokens += loc.input_tokens
        if loc.found and loc.point_px is not None:
            target_px = (int(loc.point_px[0]), int(loc.point_px[1]))

    cond_text = (
        aligned_condition.strip()
        if (aligned_condition and aligned_condition.strip())
        else f"已完成目标「{goal}」，当前洋红圆环位置已经精准到达终点区域"
    )
    hint_line = f"导航策略参考：{steer_hint.strip()}。" if (steer_hint and steer_hint.strip()) else ""

    dir_criteria = {
        "up": "下一步应正向上（12点方向）移动。",
        "up_right": "下一步应向右上方（1:30斜向）移动。",
        "right": "下一步应正向右（3点方向）移动。",
        "down_right": "下一步应向右下方（4:30斜向）移动。",
        "down": "下一步应正向下（6点方向）移动。",
        "down_left": "下一步应向左下方（7:30斜向）移动。",
        "left": "下一步应正向左（9点方向）移动。",
        "up_left": "下一步应向左上方（10:30斜向）移动。",
        "arrived": f"已经满足到达条件（{cond_text}），应立刻停止移动！",
        "blocked": "当前已触发碰撞/误吸附、遇到异常弹窗或完全被阻挡无法继续，应立即中止交回上层。",
    }
    step_criteria = {
        "large": f"距离目标或拐点还很远且前进方向宽敞无障碍，走大步（约 {round(steps_norm_map['large'] / 10.0)}% 屏宽）。",
        "medium": f"中等距离或需绕行避开周边图标/文件夹，走中步（约 {round(steps_norm_map['medium'] / 10.0)}% 屏宽）。",
        "small": f"已非常接近目标或贴近狭窄通道/边缘，精细微调小步（约 {round(steps_norm_map['small'] / 10.0)}% 屏宽）。",
    }

    for it in range(1, max_iters + 1):
        img = init_img if it == 1 else driver.screenshot()
        mid, mpath, _ = media.save_image(img, tag=f"steer_it{it}")
        last_media_id = mid
        last_path = str(mpath)

        cur = driver.active_touch()
        if cur is None:
            stop_reason = "touch_expired"
            break
        cur_px = (int(cur["x_px"]), int(cur["y_px"]))
        if not trail_px or trail_px[-1] != cur_px:
            trail_px.append(cur_px)

        hud_img = _draw_steer_hud(img, cur_px=cur_px, trail_px=trail_px, target_px=target_px)
        hud_id, _, _ = media.save_image(hud_img, tag=f"steer_hud{it}")

        if watch_box_norm is not None:
            box_px = norm_box_to_pixel(watch_box_norm, hud_img.size)
            crop = _crop_watch_image(hud_img, watch_box_norm, min_long_edge=840)
            ov = overview_with_roi(hud_img, box_px)
            input_blocks: list[dict[str, Any]] = [
                {"type": "text", "text": "【图1（全屏与轨迹）】洋红黄心圆环为当前手指拖动位置，青线为已走轨迹："},
                img_part(ov, "low"),
                {"type": "text", "text": "【图2（重点区域高清）】请结合周边障碍与目标位置决策下一步移动："},
                img_part(crop, "high"),
            ]
        else:
            input_blocks = [
                {
                    "type": "text",
                    "text": "画面中洋红黄心圆环标出了当前手指正在拖动的位置，青色折线为刚刚走过的轨迹"
                    + ("，绿色空心圆环为参考目标位置。" if target_px is not None else "。"),
                },
                img_part(hud_img, "high"),
            ]

        payload = {
            "model": model,
            "input": input_blocks,
            "questions": {
                "direction": {
                    "type": "choice",
                    "instructions": (
                        f"拖动任务：{goal}。{hint_line}"
                        "根据当前洋红圆环位置、周边障碍和终点位置，决策下一步应该朝哪个方向移动（或已到达/受阻）？"
                    ),
                    "criteria": dir_criteria,
                },
                "step_size": {
                    "type": "choice",
                    "instructions": (
                        f"拖动任务：{goal}。{hint_line}"
                        "如果下一步继续移动，应采用多大步长（确保安全避障且不冲过头）？"
                    ),
                    "criteria": step_criteria,
                },
                "arrived_check": {
                    "type": "noul",
                    "instructions": f"任务：{goal}。请判断是否已经满足到达条件：{cond_text}？",
                },
            },
        }

        with recorder.span(
            kind="substep",
            name=f"move_until_steer.iter_{it}",
            input_data={"cur_px": list(cur_px), "steps_map": steps_map},
        ) as sp:
            res = client.create_decision(payload)
            api_ok = bool(res.get("api_ok"))
            in_tok = int((res.get("response") or {}).get("usage", {}).get("total_input_tokens", 0)) if api_ok else 0
            lat = float(res.get("latency_ms", 0.0))
            cost = in_tok * DECISION1_INPUT_PRICE_PER_MILLION / 1_000_000.0
            total_cost += cost
            total_tokens += in_tok
            if recorder is not None:
                recorder.record_model_call(
                    model=model,
                    endpoint="/v1beta/decisions",
                    input_tokens=in_tok,
                    output_tokens=0,
                    latency_ms=lat,
                    cost_usd=cost,
                    api_ok=api_ok,
                    http_status=res.get("http_status"),
                )
            if not api_ok:
                sp.status = "error"
                sp.summary = f"Iter {it}: Decision-1 steer API failed"
                stop_reason = "api_error"
                break

            ans = (res.get("response") or {}).get("answers", {})
            picked_dir, dir_conf = _parse_choice(ans, "direction", set(dir_criteria.keys()))
            picked_step, step_conf = _parse_choice(ans, "step_size", set(step_criteria.keys()))
            arrived_val, _ = _parse_noul(ans, "arrived_check")
            dir_probs = ((ans.get("direction") or {}).get("probabilities")) or {}

            arrived_confirmed = (
                (arrived_val is not None and arrived_val >= 0.78)
                or (picked_dir == "arrived" and (arrived_val is None or arrived_val >= 0.62))
            )
            if arrived_confirmed:
                converged = True
                stop_reason = "arrived"
                sp.status = "ok"
                sp.summary = f"Iter {it}: ARRIVED (dir={picked_dir}, arrived={arrived_val})"
                sp.output = {
                    "direction": picked_dir,
                    "dir_conf": dir_conf,
                    "arrived_score": arrived_val,
                    "converged": True,
                }
                sp.artifacts = {"screenshot_id": mid, "hud_id": hud_id}
                cur_norm = list(pixel_to_norm(cur_px[0], cur_px[1], (w, h)))
                history.append(
                    {
                        "iter": it,
                        "direction": picked_dir,
                        "step_size": None,
                        "arrived_score": arrived_val,
                        "cur_norm": cur_norm,
                        "cur_px": list(cur_px),
                        "media_id": mid,
                        "hud_id": hud_id,
                    }
                )
                break

            # If `arrived` won choice weakly while `arrived_check < 0.62`, fall back to top compass direction
            if picked_dir == "arrived" and dir_probs:
                compass_candidates = [(float(v), str(k)) for k, v in dir_probs.items() if str(k) in DIRECTION_VECTORS]
                if compass_candidates:
                    compass_candidates.sort(reverse=True)
                    picked_dir = compass_candidates[0][1]

            if picked_dir == "blocked" or picked_dir not in DIRECTION_VECTORS:
                stop_reason = "blocked" if picked_dir == "blocked" else "invalid_direction"
                sp.status = "not_found"
                sp.summary = f"Iter {it}: {stop_reason} (dir={picked_dir}, conf={dir_conf})"
                sp.output = {"direction": picked_dir, "dir_conf": dir_conf, "arrived_score": arrived_val}
                sp.artifacts = {"screenshot_id": mid, "hud_id": hud_id}
                cur_norm = list(pixel_to_norm(cur_px[0], cur_px[1], (w, h)))
                history.append(
                    {
                        "iter": it,
                        "direction": picked_dir,
                        "step_size": None,
                        "arrived_score": arrived_val,
                        "cur_norm": cur_norm,
                        "cur_px": list(cur_px),
                        "media_id": mid,
                        "hud_id": hud_id,
                    }
                )
                break

            step_key = picked_step if picked_step in steps_map else "medium"
            step_px = steps_map[step_key]
            step_norm_val = steps_norm_map[step_key]
            nx_px, ny_px = compute_directional_target_px(
                cur_px[0],
                cur_px[1],
                (w, h),
                direction=picked_dir,
                distance_px=float(step_px),
            )
            cur_norm = list(pixel_to_norm(cur_px[0], cur_px[1], (w, h)))
            next_norm = list(pixel_to_norm(nx_px, ny_px, (w, h)))
            driver.touch_move(touch_id, nx_px, ny_px, steps=5, step_delay_ms=22)
            if wait_after_move_s > 0:
                time.sleep(min(float(wait_after_move_s), 2.0))

            sp.status = "ok"
            sp.summary = f"Iter {it}: steer {picked_dir} ({step_key}={step_norm_val}) -> norm={next_norm} (arrived={arrived_val})"
            sp.output = {
                "direction": picked_dir,
                "dir_conf": dir_conf,
                "step_size": step_key,
                "step_norm": step_norm_val,
                "step_px": step_px,
                "next_norm": next_norm,
                "next_px": [nx_px, ny_px],
                "arrived_score": arrived_val,
                "top_dir_probs": dict(sorted(((str(k), round(float(v), 3)) for k, v in dir_probs.items()), key=lambda kv: -kv[1])[:4]),
            }
            sp.artifacts = {"screenshot_id": mid, "hud_id": hud_id}
            history.append(
                {
                    "iter": it,
                    "direction": picked_dir,
                    "step_size": step_key,
                    "step_norm": step_norm_val,
                    "step_px": step_px,
                    "from_norm": cur_norm,
                    "to_norm": next_norm,
                    "from_px": list(cur_px),
                    "to_px": [nx_px, ny_px],
                    "arrived_score": arrived_val,
                    "media_id": mid,
                    "hud_id": hud_id,
                }
            )

            # Anti-oscillation guard: if last 4 moves span < 35px total bounding box, bail out cleanly
            if len(trail_px) >= 4:
                recent = trail_px[-3:] + [(nx_px, ny_px)]
                xs = [p[0] for p in recent]
                ys = [p[1] for p in recent]
                if (max(xs) - min(xs)) <= 35 and (max(ys) - min(ys)) <= 35:
                    stop_reason = "oscillation_detected"
                    break

    if not converged:
        final_img = driver.screenshot()
        last_media_id, mpath, _ = media.save_image(final_img, tag="steer_final")
        last_path = str(mpath)
        if stop_reason is None:
            stop_reason = "max_iters"

    return {
        "converged": converged,
        "stop_reason": stop_reason,
        "axis": "steer",
        "steps_map_px": steps_map,
        "iterations": len(history),
        "total_tokens": total_tokens,
        "total_cost_usd": round(total_cost, 6),
        "history": history,
        "last_media_id": last_media_id,
        "last_path": last_path,
    }
