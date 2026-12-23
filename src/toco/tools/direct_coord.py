"""Zero-overlay, zero-detector Direct 0-1000 Coordinate Grounding backend for Gemini Decision-2.

Exploits Gemini's native 0-1000 spatial grounding via compact 50-bin (default, step=20)
or 100-bin (step=10) X/Y choice distributions in ONE single Decision-2 request (~1.1s,
~2,040 tok, $0.00020/tap on a clean `medium`-res screenshot), fused with:
  1) Always-on Popup Sentinel (`popup_present` + `popup_kind`)
  2) Optional Precondition Guard (`precondition_ok`)
  3) Full-exposure Existence Check (`target_exist`)
  4) Peak-anchored local probability-weighted expectation (immune to bimodal midpoint drift)
  5) Uncertainty-triggered automatic local zoom-crop refinement for ultra-tiny/ambiguous targets.

Note: Kept alongside `locate.py` (5x11->7x7 grid fallback) so non-direct backends remain selectable.
"""
from __future__ import annotations

import math
import time
from typing import Any

from PIL import Image

from toco.models.gateway import DECISION_INPUT_PRICE_PER_MILLION, DecisionClient
from toco.tools.locate import _parse_choice, _parse_noul, img_part
from toco.tools.recorder import RunRecorder


def make_axis_bins(n_bins: int = 50) -> tuple[dict[str, str], dict[str, float], list[str]]:
    """Build ultra-compact criteria dict `{"00": "0", "01": "20", ...}` and bin centers in [0..1000]."""
    n = max(10, min(100, int(n_bins)))
    step = 1000.0 / float(n)
    keys = [f"{i:02d}" for i in range(n)]
    criteria = {k: str(int(round(i * step))) for i, k in enumerate(keys)}
    centers = {k: (i + 0.5) * step for i, k in enumerate(keys)}
    return criteria, centers, keys


def decode_axis_distribution(
    probs: dict[str, float] | None,
    keys: list[str],
    centers: dict[str, float],
    *,
    fallback_key: str | None = None,
    window_radius: int = 2,
) -> dict[str, Any]:
    """Decode calibrated 1D bin probabilities into a continuous [0..1000] coordinate.

    Uses **peak-anchored local expectation** over `[k*-radius .. k*+radius]` around the
    argmax bin `k*` so a secondary distractor icon elsewhere on screen can NEVER drag
    the click point into empty space between two modes, while still surfacing `local_mass`
    and `global_std` so uncertain/bimodal predictions cleanly trigger local zoom refinement.
    """
    n = len(keys)
    vec = [max(0.0, float((probs or {}).get(k, 0.0))) for k in keys]
    total = sum(vec)
    if total <= 1e-9:
        k_fb = fallback_key if fallback_key in centers else keys[n // 2]
        val = float(centers[k_fb])
        return {
            "coord": round(val, 2),
            "argmax_key": k_fb,
            "argmax_coord": round(val, 2),
            "argmax_prob": 0.0,
            "local_mass": 0.0,
            "wide_mass": 0.0,
            "global_std": 500.0,
            "uncertain": True,
        }

    norm_p = [v / total for v in vec]
    max_p = max(norm_p)
    top_indices = [i for i, p in enumerate(norm_p) if p >= max_p - 1e-6]
    best_i = top_indices[len(top_indices) // 2]
    best_k = keys[best_i]
    best_p = norm_p[best_i]

    lo = max(0, best_i - window_radius)
    hi = min(n - 1, best_i + window_radius)
    local_mass = sum(norm_p[lo : hi + 1])
    wlo = max(0, best_i - max(5, window_radius * 3))
    whi = min(n - 1, best_i + max(5, window_radius * 3))
    wide_mass = sum(norm_p[wlo : whi + 1])
    if local_mass > 1e-9:
        coord = sum(norm_p[i] * centers[keys[i]] for i in range(lo, hi + 1)) / local_mass
    else:
        coord = centers[best_k]

    mean_all = sum(norm_p[i] * centers[keys[i]] for i in range(n))
    var_all = sum(norm_p[i] * ((centers[keys[i]] - mean_all) ** 2) for i in range(n))
    global_std = math.sqrt(max(0.0, var_all))

    return {
        "coord": round(float(coord), 2),
        "argmax_key": best_k,
        "argmax_coord": round(float(centers[best_k]), 2),
        "argmax_prob": round(float(best_p), 4),
        "local_mass": round(float(local_mass), 4),
        "wide_mass": round(float(wide_mass), 4),
        "global_std": round(float(global_std), 2),
        "uncertain": bool(local_mass < 0.72 or global_std > 120.0),
    }


def _extract_axis_modes(
    probs: dict[str, float] | None,
    keys: list[str],
    centers: dict[str, float],
    *,
    max_modes: int = 2,
    min_separation_norm: float = 120.0,
    min_mass: float = 0.10,
    window_radius: int = 2,
) -> list[float]:
    """Extract up to `max_modes` well-separated peak coordinates in [0..1000] from a 1D axis distribution.

    Used to detect bimodal targets (e.g. duplicate App icons in launcher drawer, or Settings search box
    echoing the same text as a result card below) so refinement can disambiguate rows cleanly.
    """
    n = len(keys)
    vec = [max(0.0, float((probs or {}).get(k, 0.0))) for k in keys]
    total = sum(vec)
    if total <= 1e-9:
        return []
    norm_p = [v / total for v in vec]
    order = sorted(range(n), key=lambda i: norm_p[i], reverse=True)
    modes: list[float] = []
    for idx in order:
        if len(modes) >= max_modes:
            break
        lo = max(0, idx - window_radius)
        hi = min(n - 1, idx + window_radius)
        mass = sum(norm_p[lo : hi + 1])
        if mass < min_mass:
            continue
        c_val = sum(norm_p[i] * centers[keys[i]] for i in range(lo, hi + 1)) / mass
        if any(abs(c_val - m) < min_separation_norm for m in modes):
            continue
        modes.append(round(float(c_val), 2))
    return modes


def _crop_horizontal_strip_norm(
    image: Image.Image,
    cy_norm: float,
    *,
    height_frac: float = 0.34,
    min_long_edge: int = 840,
) -> tuple[Image.Image, list[float]]:
    """Crop a full-width horizontal strip (`x in [0..1000]`) centered around `cy_norm`.

    Preserves full horizontal context (wide search bars, side-by-side SKU pills, sibling drawer icons)
    and eliminates 1D marginal X/Y cross-pairing on bimodal targets.
    """
    half_y = max(120.0, min(320.0, (height_frac * 1000.0) * 0.5))
    ny0 = max(0.0, min(1000.0 - 2.0 * half_y, cy_norm - half_y))
    ny1 = min(1000.0, ny0 + 2.0 * half_y)

    w, h = image.size
    py0 = max(0, min(h - 2, int(round(ny0 / 1000.0 * h))))
    py1 = max(py0 + 2, min(h, int(round(ny1 / 1000.0 * h))))

    crop = image.convert("RGB").crop((0, py0, w, py1))
    longest = max(crop.size)
    if longest < min_long_edge:
        scale = float(min_long_edge) / float(max(1, longest))
        crop = crop.resize(
            (max(1, round(crop.size[0] * scale)), max(1, round(crop.size[1] * scale))),
            Image.Resampling.LANCZOS,
        )
    actual_box = [0.0, py0 / float(h) * 1000.0, 1000.0, py1 / float(h) * 1000.0]
    return crop, actual_box


def _crop_roi_around_norm(
    image: Image.Image,
    cx_norm: float,
    cy_norm: float,
    *,
    roi_frac: float = 0.40,
    min_long_edge: int = 840,
) -> tuple[Image.Image, list[float]]:
    """Crop a clean ROI of size `roi_frac` around `(cx_norm, cy_norm)` clamped inside [0..1000].

    Returns `(upscaled_crop_image, [nx0, ny0, nx1, ny1])` in full-screen [0..1000] coordinates.
    """
    half = max(120.0, min(400.0, (roi_frac * 1000.0) * 0.5))
    nx0 = max(0.0, min(1000.0 - 2.0 * half, cx_norm - half))
    ny0 = max(0.0, min(1000.0 - 2.0 * half, cy_norm - half))
    nx1 = min(1000.0, nx0 + 2.0 * half)
    ny1 = min(1000.0, ny0 + 2.0 * half)

    w, h = image.size
    px0 = max(0, min(w - 2, int(round(nx0 / 1000.0 * w))))
    py0 = max(0, min(h - 2, int(round(ny0 / 1000.0 * h))))
    px1 = max(px0 + 2, min(w, int(round(nx1 / 1000.0 * w))))
    py1 = max(py0 + 2, min(h, int(round(ny1 / 1000.0 * h))))

    crop = image.convert("RGB").crop((px0, py0, px1, py1))
    longest = max(crop.size)
    if longest < min_long_edge:
        scale = float(min_long_edge) / float(max(1, longest))
        crop = crop.resize(
            (max(1, round(crop.size[0] * scale)), max(1, round(crop.size[1] * scale))),
            Image.Resampling.LANCZOS,
        )
    # Exact normalized box after integer pixel rounding
    actual_box = [px0 / float(w) * 1000.0, py0 / float(h) * 1000.0, px1 / float(w) * 1000.0, py1 / float(h) * 1000.0]
    return crop, actual_box


POPUP_GUARD_DEFAULT_THRESHOLD = 0.65

POPUP_GUARD_QUESTIONS: dict[str, Any] = {
    "popup_present": {
        "type": "noul",
        "instructions": (
            "当前屏幕是否存在阻塞下方交互的居中弹窗/遮罩广告/带操作或关闭按钮的福利领券弹窗/权限提示，"
            "或者整个页面本身就是需要人工介入的敏感风控页面（账号登录页、短信验证码页、人机验证 CAPTCHA、订单结算/立即支付/确认付款页）？"
            "（注意：无关闭按钮、自动消失的半透明提示横幅/黑底 Toast 通知如「恭喜抢到XX元补贴」，以及正常底部导航、输入法键盘、详情页主体或普通信息流卡片均不算弹窗）"
        ),
    },
    "popup_kind": {
        "type": "choice",
        "instructions": "如果当前屏幕存在阻塞交互的弹窗浮层，或整页属于登录/验证码/支付结算等敏感风控页，请判断它的真实性质；正常页面或无交互半透明 Toast 提示条请选 none。",
        "criteria": {
            "none": "正常业务页面，没有阻塞交互的弹窗遮挡（含无关闭按钮的瞬时半透明提示 Toast），也不是登录/支付/验证码风控页",
            "ad_or_noise": "纯广告、好评引导、更新提示、邀请助力或无关营销推广弹窗（应直接关闭）",
            "valuable_benefit": "带领取/立即使用或关闭按钮、阻塞下方交互的真实高价值优惠券、红包或领奖福利弹窗（无按钮的纯文字 Toast 不算）",
            "auth_or_risk": "弹窗或全屏形式的账号登录、短信验证码、人机验证(CAPTCHA)、支付确认/立即支付/提交付款订单或敏感权限风险界面（必须交还人工）",
        },
    },
}


def locate_direct_coord(
    client: DecisionClient,
    image: Image.Image,
    intent_desc: str,
    *,
    n_bins: int = 50,
    resolution: str = "medium",
    precondition: str | None = None,
    precondition_threshold: float = 0.60,
    check_popup: bool = True,
    popup_threshold: float = 0.65,
    exist_threshold: float = 0.60,
    auto_refine: bool = True,
    force_refine: bool = False,
    refine_local_mass_min: float = 0.72,
    refine_std_max: float = 120.0,
    refine_roi_frac: float = 0.40,
    extra_questions: dict[str, dict[str, Any]] | None = None,
    model: str = "gemini-decision-2",
    recorder: RunRecorder | None = None,
) -> dict[str, Any]:
    """One-shot raw-image 0-1000 direct coordinate locator with optional automatic zoom-crop refinement.

    Returns a structured dict with:
      - `route`: `"TAP_DIRECT" | "POPUP_AD" | "POPUP_BENEFIT" | "POPUP_RISK" | "PRECONDITION_FAILED" | "NOT_ON_PAGE" | "API_ERROR"`
      - `point_norm`: `[x, y]` in `[0..1000]`
      - `point_px`: `[x_px, y_px]`
      - `refined`: whether local zoom-crop refinement ran
      - `x_diag`, `y_diag`, `popup`, `precondition_score`, `exist_score`, `cost_usd`, `latency_ms`
    """
    crit, centers, keys = make_axis_bins(n_bins)
    step_str = str(int(round(1000.0 / len(keys))))
    valid_keys = set(keys)

    q_spec: dict[str, Any] = {
        "target_exist": {
            "type": "noul",
            "instructions": (
                f"结合当前页面所处状态判断：页面中是否存在符合「{intent_desc}」要求、"
                "且完整露出未被边缘截断、可直接点击的目标控件？"
            ),
        },
        "target_x": {
            "type": "choice",
            "instructions": f"目标「{intent_desc}」中心点的水平归一化坐标 X（0~1000，从左到右）：",
            "criteria": crit,
        },
        "target_y": {
            "type": "choice",
            "instructions": f"目标「{intent_desc}」中心点的垂直归一化坐标 Y（0~1000，从上到下）：",
            "criteria": crit,
        },
    }

    if precondition and str(precondition).strip():
        q_spec["precondition_ok"] = {
            "type": "noul",
            "instructions": f"仅观察手机屏幕画面判断前置条件是否已经满足：{precondition.strip()}",
        }

    if check_popup:
        q_spec["popup_present"] = POPUP_GUARD_QUESTIONS["popup_present"]
        q_spec["popup_kind"] = POPUP_GUARD_QUESTIONS["popup_kind"]

    if extra_questions:
        for eq_id, eq_spec in extra_questions.items():
            if eq_id not in q_spec and isinstance(eq_spec, dict):
                q_spec[eq_id] = eq_spec

    payload = {
        "model": model,
        "input": [
            {
                "type": "text",
                "text": f"手机屏幕原图 0~1000 归一化坐标（X左到右，Y上到下，每档步长 {step_str}，选项数值为区间起点）。",
            },
            img_part(image.convert("RGB"), resolution),
        ],
        "questions": q_spec,
    }

    t0 = time.perf_counter()
    res = client.create_decision(payload)
    lat_ms = (time.perf_counter() - t0) * 1000.0
    api_calls = 1
    api_ok = bool(res.get("api_ok"))
    in_tok = int((res.get("response") or {}).get("usage", {}).get("total_input_tokens", 0)) if api_ok else 0
    cost = in_tok * DECISION_INPUT_PRICE_PER_MILLION / 1_000_000.0
    if recorder is not None:
        recorder.record_model_call(
            model=model,
            endpoint="/v1beta/decisions",
            input_tokens=in_tok,
            output_tokens=0,
            latency_ms=float(res.get("latency_ms", lat_ms)),
            cost_usd=cost,
            api_ok=api_ok,
            http_status=res.get("http_status"),
        )

    ans = (res.get("response") or {}).get("answers") or {} if api_ok else {}
    ex_s, _ = _parse_noul(ans, "target_exist")
    exist_score = round(float(ex_s) if ex_s is not None else 0.0, 4)

    xk, _ = _parse_choice(ans, "target_x", valid_keys)
    yk, _ = _parse_choice(ans, "target_y", valid_keys)
    x_diag = decode_axis_distribution((ans.get("target_x") or {}).get("probabilities"), keys, centers, fallback_key=xk)
    y_diag = decode_axis_distribution((ans.get("target_y") or {}).get("probabilities"), keys, centers, fallback_key=yk)

    pre_ok = True
    pre_score: float | None = None
    if precondition and str(precondition).strip():
        ps, _ = _parse_noul(ans, "precondition_ok")
        pre_score = round(float(ps) if ps is not None else 0.0, 4)
        pre_ok = pre_score >= precondition_threshold

    popup_info: dict[str, Any] = {"present": False, "score": 0.0, "kind": "none", "kind_conf": 0.0}
    if check_popup:
        pp_s, _ = _parse_noul(ans, "popup_present")
        pp_f = round(float(pp_s) if pp_s is not None else 0.0, 4)
        pk_kind, pk_kc = _parse_choice(ans, "popup_kind", {"none", "ad_or_noise", "valuable_benefit", "auth_or_risk"})
        popup_info = {
            "present": bool(pp_f >= popup_threshold and pk_kind and pk_kind != "none"),
            "score": pp_f,
            "kind": str(pk_kind or "none"),
            "kind_conf": round(float(pk_kc or 0.0), 4),
        }

    extra_answers: dict[str, Any] = {}
    if extra_questions and api_ok:
        for eq_id, eq_spec in extra_questions.items():
            qtype = str(eq_spec.get("type") or "noul")
            if qtype == "choice":
                ck, cconf = _parse_choice(ans, eq_id, set((eq_spec.get("criteria") or {}).keys()))
                extra_answers[eq_id] = {"choice": ck, "confidence": cconf}
            else:
                nv, nconf = _parse_noul(ans, eq_id)
                extra_answers[eq_id] = {
                    "score": round(float(nv), 4) if nv is not None else None,
                    "confidence": round(float(nconf), 4) if nconf is not None else None,
                }

    # Priority routing: API error > Popup > Precondition > Existence > Direct Coordinate (+ optional refine)
    if not api_ok:
        route = "API_ERROR"
    elif popup_info["present"]:
        if popup_info["kind"] == "auth_or_risk":
            route = "POPUP_RISK"
        elif popup_info["kind"] == "valuable_benefit":
            route = "POPUP_BENEFIT"
        else:
            route = "POPUP_AD"
    elif not pre_ok:
        route = "PRECONDITION_FAILED"
    elif exist_score < exist_threshold:
        route = "NOT_ON_PAGE"
    else:
        route = "TAP_DIRECT"

    final_x = float(x_diag["coord"])
    final_y = float(y_diag["coord"])
    refined = False
    refine_info: dict[str, Any] | None = None

    # Wide full-width bars (e.g. Android Settings rows, search bars) naturally have a flat
    # unimodal X plateau while Y is razor sharp; skip redundant zoom-crop refine in that case.
    x_flat_plateau = (
        y_diag["local_mass"] >= 0.80
        and y_diag["global_std"] <= refine_std_max
        and x_diag.get("wide_mass", 0.0) >= 0.85
        and x_diag["global_std"] <= 160.0
    )
    x_uncertain = (not x_flat_plateau) and (
        x_diag["local_mass"] < refine_local_mass_min or x_diag["global_std"] > refine_std_max
    )
    y_uncertain = y_diag["local_mass"] < refine_local_mass_min or y_diag["global_std"] > refine_std_max

    needs_refine = (
        route == "TAP_DIRECT"
        and (
            force_refine
            or (auto_refine and (x_uncertain or y_uncertain))
        )
    )

    if needs_refine:
        x_modes = _extract_axis_modes((ans.get("target_x") or {}).get("probabilities"), keys, centers)
        y_modes = _extract_axis_modes((ans.get("target_y") or {}).get("probabilities"), keys, centers)

        def _run_refine_pass(
            crop_img: Image.Image,
            roi_box: list[float],
            *,
            mode_label: str,
        ) -> tuple[bool, float | None, dict[str, Any] | None, dict[str, Any] | None]:
            nonlocal api_calls, lat_ms, in_tok, cost
            api_calls += 1
            t_r0 = time.perf_counter()
            scope_hint = (
                "这是从原图截取的全宽横向条带高清图"
                if mode_label.startswith("strip")
                else "这是从原图截取的高清局部放大图"
            )
            r_res = client.create_decision(
                {
                    "model": model,
                    "input": [
                        {
                            "type": "text",
                            "text": (
                                f"{scope_hint}，使用局部 0~1000 归一化坐标（X左到右，Y上到下，步长 {step_str}）。"
                                "请精确定位目标在当前局部图中的中心点坐标。"
                            ),
                        },
                        img_part(crop_img, resolution),
                    ],
                    "questions": {
                        "r_exist": {
                            "type": "noul",
                            "instructions": f"当前局部图中是否清晰包含目标「{intent_desc}」？",
                        },
                        "r_x": {"type": "choice", "instructions": f"目标「{intent_desc}」在局部图中的 X（0~1000）：", "criteria": crit},
                        "r_y": {"type": "choice", "instructions": f"目标「{intent_desc}」在局部图中的 Y（0~1000）：", "criteria": crit},
                    },
                }
            )
            r_ms = (time.perf_counter() - t_r0) * 1000.0
            lat_ms += r_ms
            if not r_res.get("api_ok"):
                if recorder is not None:
                    recorder.record_model_call(
                        model=model,
                        endpoint="/v1beta/decisions",
                        input_tokens=0,
                        output_tokens=0,
                        latency_ms=float(r_res.get("latency_ms", r_ms)),
                        cost_usd=0.0,
                        api_ok=False,
                        http_status=r_res.get("http_status"),
                    )
                return False, None, None, None
            r_tok = int((r_res.get("response") or {}).get("usage", {}).get("total_input_tokens", 0))
            r_cost = r_tok * DECISION_INPUT_PRICE_PER_MILLION / 1_000_000.0
            in_tok += r_tok
            cost += r_cost
            if recorder is not None:
                recorder.record_model_call(
                    model=model,
                    endpoint="/v1beta/decisions",
                    input_tokens=r_tok,
                    output_tokens=0,
                    latency_ms=float(r_res.get("latency_ms", r_ms)),
                    cost_usd=r_cost,
                    api_ok=True,
                    http_status=r_res.get("http_status"),
                )
            r_ans = (r_res.get("response") or {}).get("answers") or {}
            r_ex_v, _ = _parse_noul(r_ans, "r_exist")
            rxk, _ = _parse_choice(r_ans, "r_x", valid_keys)
            ryk, _ = _parse_choice(r_ans, "r_y", valid_keys)
            rx_d = decode_axis_distribution((r_ans.get("r_x") or {}).get("probabilities"), keys, centers, fallback_key=rxk)
            ry_d = decode_axis_distribution((r_ans.get("r_y") or {}).get("probabilities"), keys, centers, fallback_key=ryk)
            return True, (float(r_ex_v) if r_ex_v is not None else None), rx_d, ry_d

        # Pass 1: Standard local zoom-crop around peak preserves maximum zoom precision for small icons.
        crop1, box1 = _crop_roi_around_norm(image, final_x, final_y, roi_frac=refine_roi_frac)
        pass1_mode = "box_primary"

        r_ok, r_ex, rx_d, ry_d = _run_refine_pass(crop1, box1, mode_label=pass1_mode)
        active_box = box1
        active_mode = pass1_mode
        recovered_via: str | None = None

        # High-confidence bimodal / wide-bar recovery:
        # If coarse check was confident (exist >= 0.70) and the narrow box EXPLICITLY rejected (r_ex < 0.50,
        # not missing r_exist), disambiguate with full-width horizontal strip(s) around primary/secondary Y modes
        # to recover from 1D X/Y cross-pairing or wide-bar context loss (e.g. dark search bars, duplicate icons).
        if r_ok and r_ex is not None and r_ex < 0.50 and exist_score >= 0.70:
            candidate_strips: list[tuple[str, float]] = [("strip_primary_y", final_y)]
            for idx_m, ym in enumerate(y_modes):
                if abs(ym - final_y) >= 120.0:
                    candidate_strips.append((f"strip_alt_y_{idx_m}", ym))
                    break
            for strip_label, strip_y in candidate_strips:
                s_crop, s_box = _crop_horizontal_strip_norm(image, strip_y, height_frac=0.34)
                s_ok, s_ex, s_rxd, s_ryd = _run_refine_pass(s_crop, s_box, mode_label=strip_label)
                if not s_ok:
                    continue
                if s_ex is not None and s_ex >= 0.50 and s_rxd is not None and s_ryd is not None:
                    r_ok, r_ex, rx_d, ry_d = s_ok, s_ex, s_rxd, s_ryd
                    active_box = s_box
                    active_mode = strip_label
                    recovered_via = strip_label
                    break
                # Keep the highest r_exist diagnostic if all attempts reject
                if s_ex is not None and (r_ex is None or s_ex > r_ex):
                    r_ex = s_ex
                    active_box = s_box
                    active_mode = strip_label

        if r_ok:
            if r_ex is None or r_ex < 0.50 or rx_d is None or ry_d is None:
                route = "NOT_ON_PAGE"
                refine_info = {
                    "mode": active_mode,
                    "roi_box_norm": [round(v, 1) for v in active_box],
                    "coarse_exist": exist_score,
                    "r_exist": round(float(r_ex), 4) if r_ex is not None else None,
                    "rejected_by_refine": True,
                    "x_modes": x_modes,
                    "y_modes": y_modes,
                    "coarse_norm": [x_diag["coord"], y_diag["coord"]],
                }
            else:
                # Project local crop [0..1000] cleanly back to full-screen [0..1000]
                mapped_x = active_box[0] + (rx_d["coord"] / 1000.0) * (active_box[2] - active_box[0])
                mapped_y = active_box[1] + (ry_d["coord"] / 1000.0) * (active_box[3] - active_box[1])
                final_x = max(0.0, min(1000.0, round(mapped_x, 2)))
                final_y = max(0.0, min(1000.0, round(mapped_y, 2)))
                refined = True
                refine_info = {
                    "mode": active_mode,
                    "recovered_via": recovered_via,
                    "roi_box_norm": [round(v, 1) for v in active_box],
                    "r_exist": round(float(r_ex), 4),
                    "local_x": rx_d,
                    "local_y": ry_d,
                    "x_modes": x_modes,
                    "y_modes": y_modes,
                    "coarse_norm": [x_diag["coord"], y_diag["coord"]],
                }
        else:
            if x_uncertain or y_uncertain:
                # Coarse distribution was too uncertain to tap safely and zoom-crop refine failed.
                api_ok = False
                route = "API_ERROR"
            refine_info = {
                "mode": active_mode,
                "roi_box_norm": [round(v, 1) for v in active_box],
                "refine_api_ok": False,
                "coarse_norm": [x_diag["coord"], y_diag["coord"]],
            }

    w, h = image.size
    pt_norm = [round(final_x, 1), round(final_y, 1)] if route == "TAP_DIRECT" else None
    pt_px = (
        [
            max(0, min(w - 1, int(round(final_x / 1000.0 * w)))),
            max(0, min(h - 1, int(round(final_y / 1000.0 * h)))),
        ]
        if route == "TAP_DIRECT"
        else None
    )

    return {
        "api_ok": api_ok,
        "api_calls": api_calls,
        "backend": f"direct_{len(keys)}x{len(keys)}",
        "route": route,
        "exist_score": exist_score,
        "point_norm": pt_norm,
        "point_px": pt_px,
        "refined": refined,
        "refine_info": refine_info,
        "x_diag": x_diag,
        "y_diag": y_diag,
        "precondition_ok": pre_ok,
        "precondition_score": pre_score,
        "popup": popup_info,
        "extra_answers": extra_answers,
        "input_tokens": in_tok,
        "cost_usd": round(cost, 6),
        "latency_ms": round(lat_ms, 1),
    }
