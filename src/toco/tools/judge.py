"""Shared Decision-1 visual judge & crosshair target verification primitives.

Used uniformly across all 3 layers:
- Layer 1: `decide(...)` readonly tool & `locate/tap(..., verify_target=True)`
- Layer 2: `move_until(...)` arrival/state checks
- Layer 3: `run_plan(...)` post-step `expect` audits, `repeat_until` guards, and `branch` routers
"""
from __future__ import annotations

from typing import Any

from PIL import Image, ImageDraw

from toco.core.coords import norm_box_to_pixel, pixel_to_norm
from toco.models.gateway import DECISION1_INPUT_PRICE_PER_MILLION, DecisionClient
from toco.storage.media import MediaStore
from toco.tools.locate import _parse_choice, _parse_noul, img_part, overview_with_roi, resolution_scale
from toco.tools.recorder import RunRecorder


def _crop_and_upscale(image: Image.Image, box_norm: list[float], *, min_long_edge: int = 840) -> Image.Image:
    box_px = norm_box_to_pixel(box_norm, image.size)
    crop = image.crop(tuple(box_px))
    longest = max(crop.size)
    if longest < min_long_edge:
        scale = float(min_long_edge) / float(max(1, longest))
        crop = crop.resize(
            (max(1, round(crop.size[0] * scale)), max(1, round(crop.size[1] * scale))),
            Image.Resampling.LANCZOS,
        )
    return crop


def draw_crosshair_marker(
    image: Image.Image,
    point_px: tuple[int, int],
    *,
    radius: int | None = None,
) -> Image.Image:
    """Draw a high-contrast, resolution-adaptive hollow magenta/white crosshair at `point_px`.

    Keeps an open window between the tiny center bullseye and outer ring so small icons (`0`, `⋮`)
    remain completely legible underneath the reticle at any screen resolution.
    """
    out = image.convert("RGB").copy()
    draw = ImageDraw.Draw(out)
    x, y = int(point_px[0]), int(point_px[1])
    s = resolution_scale(image.size)
    eff_r = max(8, int(round(24 * s))) if radius is None else max(6, int(radius))
    arm = int(round(eff_r * 1.9))
    inner_gap = max(3, int(round(eff_r * 0.55)))
    halo_w = max(3, int(round(eff_r / 4.2)))
    ring_w = max(2, int(round(eff_r / 6.5)))
    line_w = max(2, int(round(eff_r / 8.0)))
    dot_r = max(2, min(5, int(round(eff_r / 5.5))))
    # White outer halo for contrast on dark backgrounds
    draw.ellipse((x - eff_r - 1, y - eff_r - 1, x + eff_r + 1, y + eff_r + 1), outline=(255, 255, 255), width=halo_w)
    draw.line((x - arm, y, x - inner_gap, y), fill=(255, 255, 255), width=halo_w)
    draw.line((x + inner_gap, y, x + arm, y), fill=(255, 255, 255), width=halo_w)
    draw.line((x, y - arm, x, y - inner_gap), fill=(255, 255, 255), width=halo_w)
    draw.line((x, y + inner_gap, x, y + arm), fill=(255, 255, 255), width=halo_w)
    # Vivid magenta inner reticle + crisp center bullseye
    draw.ellipse((x - eff_r, y - eff_r, x + eff_r, y + eff_r), outline=(236, 72, 153), width=ring_w)
    draw.line((x - arm, y, x - inner_gap, y), fill=(236, 72, 153), width=line_w)
    draw.line((x + inner_gap, y, x + arm, y), fill=(236, 72, 153), width=line_w)
    draw.line((x, y - arm, x, y - inner_gap), fill=(236, 72, 153), width=line_w)
    draw.line((x, y + inner_gap, x, y + arm), fill=(236, 72, 153), width=line_w)
    draw.ellipse((x - dot_r, y - dot_r, x + dot_r, y + dot_r), fill=(250, 204, 21), outline=(0, 0, 0), width=1)
    return out


def _render_highres_marked_crop(
    image: Image.Image,
    point_px: tuple[int, int],
    box_px: list[int],
    *,
    min_long_edge: int = 840,
) -> Image.Image:
    """Crop clean unmarked ROI, upscale to `min_long_edge`, then paint a razor-sharp hollow crosshair."""
    crop = image.crop(tuple(box_px)).convert("RGB")
    bw, bh = crop.size
    longest = max(bw, bh, 1)
    if longest < min_long_edge:
        scale = float(min_long_edge) / float(longest)
        crop = crop.resize(
            (max(1, round(bw * scale)), max(1, round(bh * scale))),
            Image.Resampling.LANCZOS,
        )
    else:
        scale = 1.0
    local_x = int(round((point_px[0] - box_px[0]) * scale))
    local_y = int(round((point_px[1] - box_px[1]) * scale))
    local_x = max(0, min(crop.size[0] - 1, local_x))
    local_y = max(0, min(crop.size[1] - 1, local_y))
    return draw_crosshair_marker(crop, (local_x, local_y), radius=20)


def ask_decision(
    client: DecisionClient,
    image: Image.Image,
    *,
    question: str,
    choices: dict[str, str] | None = None,
    watch_box_norm: list[float] | None = None,
    threshold: float = 0.65,
    resolution: str = "high",
    model: str = "gemini-decision-1",
    recorder: RunRecorder | None = None,
) -> dict[str, Any]:
    """Run a single structured Decision-1 visual judgment (yes/no `noul` or multi-way `choice`)."""
    if watch_box_norm is not None:
        box_px = norm_box_to_pixel(watch_box_norm, image.size)
        crop = _crop_and_upscale(image, watch_box_norm, min_long_edge=840)
        ov = overview_with_roi(image, box_px)
        input_blocks: list[dict[str, Any]] = [
            {"type": "text", "text": "【图1（全屏参考）】亮红框标出重点观察区域："},
            img_part(ov, "low"),
            {"type": "text", "text": "【图2（红框区域高清放大）】请严格观察图2细节作出判断："},
            img_part(crop, "high"),
        ]
    else:
        input_blocks = [img_part(image, resolution)]

    if choices:
        q_spec: dict[str, Any] = {
            "answer": {
                "type": "choice",
                "instructions": question,
                "criteria": {str(k): str(v) for k, v in choices.items()},
            }
        }
    else:
        q_spec = {
            "answer": {
                "type": "noul",
                "instructions": question,
            }
        }

    res = client.create_decision({"model": model, "input": input_blocks, "questions": q_spec})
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
    if choices:
        picked, conf = _parse_choice(ans, "answer", set(choices.keys()))
        probs = ((ans.get("answer") or {}).get("probabilities")) or {}
        return {
            "api_ok": api_ok,
            "mode": "choice",
            "choice": picked,
            "confidence": round(float(conf), 4) if conf is not None else None,
            "probabilities": {str(k): round(float(v), 4) for k, v in probs.items()},
            "input_tokens": in_tok,
            "latency_ms": round(lat, 2),
            "cost_usd": round(cost, 6),
        }

    score, conf = _parse_noul(ans, "answer")
    passed = bool(score is not None and score >= float(threshold))
    return {
        "api_ok": api_ok,
        "mode": "noul",
        "yes": passed,
        "score": round(float(score), 4) if score is not None else None,
        "confidence": round(float(conf), 4) if conf is not None else None,
        "threshold": float(threshold),
        "input_tokens": in_tok,
        "latency_ms": round(lat, 2),
        "cost_usd": round(cost, 6),
    }


def verify_marked_target(
    client: DecisionClient,
    image: Image.Image,
    point_px: tuple[int, int],
    target_desc: str,
    *,
    media: MediaStore | None = None,
    recorder: RunRecorder | None = None,
    threshold: float = 0.65,
    model: str = "gemini-decision-1",
) -> dict[str, Any]:
    """Draw a crisp resolution-adaptive hollow crosshair at `point_px` and verify it lands on `target_desc`.

    Draws the full-screen preview with a proportionally scaled reticle AND paints a fresh razor-sharp
    reticle AFTER upscaling the clean ROI crop to 840px so low-resolution capture frames never blur
    or obscure small icons underneath the marker.
    """
    marked_full = draw_crosshair_marker(image, point_px)
    nx, ny = pixel_to_norm(point_px[0], point_px[1], image.size)
    roi_norm = [
        max(0.0, nx - 190.0),
        max(0.0, ny - 150.0),
        min(1000.0, nx + 190.0),
        min(1000.0, ny + 150.0),
    ]
    box_px = norm_box_to_pixel(roi_norm, image.size)
    ov = overview_with_roi(marked_full, box_px)
    highres_crop = _render_highres_marked_crop(image, point_px, box_px, min_long_edge=840)

    marked_id: str | None = None
    marked_path: str | None = None
    if media is not None:
        marked_id, p, _ = media.save_image(marked_full, tag="verify_mark")
        marked_path = str(p)

    question = (
        f"画面中亮洋红色空心圆环十字准星与黄色圆心标出了待点击点位。"
        f"请严格核查图2高清放大区域：该黄色圆心是否准确落在目标「{target_desc}」的可点击区域内？"
    )
    input_blocks: list[dict[str, Any]] = [
        {"type": "text", "text": "【图1（全屏参考）】亮红框标出重点观察区域："},
        img_part(ov, "low"),
        {"type": "text", "text": "【图2（红框区域高清放大，空心准星中心黄点为精准落点）】请严格观察图2细节作出判断："},
        img_part(highres_crop, "high"),
    ]

    def _run_verify_call() -> dict[str, Any]:
        res = client.create_decision(
            {
                "model": model,
                "input": input_blocks,
                "questions": {"answer": {"type": "noul", "instructions": question}},
            }
        )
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
        score, conf = _parse_noul(ans, "answer")
        passed = bool(score is not None and score >= float(threshold))
        return {
            "api_ok": api_ok,
            "mode": "noul",
            "yes": passed,
            "score": round(float(score), 4) if score is not None else None,
            "confidence": round(float(conf), 4) if conf is not None else None,
            "threshold": float(threshold),
            "input_tokens": in_tok,
            "latency_ms": round(lat, 2),
            "cost_usd": round(cost, 6),
        }

    if recorder is not None:
        with recorder.span(
            kind="substep",
            name="verify_target",
            input_data={"target": target_desc, "point_px": list(point_px), "point_norm": [nx, ny], "threshold": threshold},
        ) as sp:
            out = _run_verify_call()
            verified = bool(out["api_ok"] and out.get("yes"))
            sp.status = "ok" if verified else ("error" if not out["api_ok"] else "not_found")
            sp.summary = f"标点复核{'通过' if verified else '未通过'} (score={out.get('score')}, thr={threshold})"
            sp.output = {**out, "verified": verified, "marked_media_id": marked_id}
            if marked_id:
                sp.artifacts = {"verify_mark_id": marked_id}
    else:
        out = _run_verify_call()
        verified = bool(out["api_ok"] and out.get("yes"))

    return {
        **out,
        "verified": verified,
        "marked_media_id": marked_id,
        "marked_path": marked_path,
    }
