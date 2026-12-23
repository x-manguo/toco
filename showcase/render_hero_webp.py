#!/usr/bin/env python3
"""Render crisp 2-column (Phone + Synchronized Steps) GitHub README hero animations (EN & ZH) as animated WebP."""
from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parent.parent
VIDEO_PATH = REPO_ROOT / "showcase" / "videos" / "t06_clean.mp4"
ASSETS_DIR = REPO_ROOT / "docs" / "assets"
PREVIEW_DIR = REPO_ROOT / "showcase" / "previews"

# Output dimensions (1:1 native GitHub README column width ~920px, rendered at 2x supersampling)
OUT_W, OUT_H = 920, 540
S = 2  # Supersampling scale
W, H = OUT_W * S, OUT_H * S

# Video window: starts at 10.6s (pure Calculator UI, zero app-drawer icons) through 65.95s
T_START = 10.6
T_END = 65.95
SPEED = 1.0
FPS = 8
HOLD_END_S = 1.6  # Hold final result frame before smooth loop

# Exact frame-verified steps aligned to t06_clean.mp4 pixel transitions
STEPS: list[dict[str, Any]] = [
    {
        "t0": 10.6, "t1": 13.4, "script": 1, "kind": "TOUCH",
        "call": "tap(xy=[90, 380])",
        "en": "Expand scientific keypad panel via direct normalized coords",
        "zh": "基于已看画面直出归一化坐标，一键展开科学计算器面板",
    },
    {
        "t0": 13.4, "t1": 14.8, "script": 2, "kind": "PLAN",
        "call": "KEYS = {...}; def press_seq(seq): ...",
        "en": "Main LLM inspects 1 frame, builds KEYS map & batch tap helper",
        "zh": "主模型看图一次，自创 KEYS 坐标字典与 press_seq() 批量函数",
    },
    {
        "t0": 14.8, "t1": 27.0, "script": 2, "kind": "HELPER",
        "call": "press_seq(q1_seq)  # 16 physical taps",
        "en": "Batch-tap (128+372)×45÷15= in sandbox → 1,500 (0 LLM calls)",
        "zh": "沙盒连击 16 键计算 (128+372)×45÷15= → 1,500（零额外大模型调用）",
    },
    {
        "t0": 27.0, "t1": 29.8, "script": 2, "kind": "OCR",
        "call": "snapshot('q1_result') → ocr_text(s_q1)",
        "en": "Capture keyframe & run $0 local OCR to verify answer = 1,500",
        "zh": "显式抓拍关键帧 + 本地 0 元 OCR 提取校验结果 = 1,500",
    },
    {
        "t0": 29.8, "t1": 30.8, "script": 2, "kind": "TOUCH",
        "call": "tap(xy=KEYS['AC'], wait='instant')",
        "en": "Clear display immediately via cached AC key coordinate",
        "zh": "复用缓存坐标极速点击 AC 清空屏幕",
    },
    {
        "t0": 30.8, "t1": 34.0, "script": 2, "kind": "CAMERA",
        "call": "tap(KEYS['√']) → snapshot('after_sqrt')",
        "en": "Probe whether √ auto-inserts '(' before running Q2 script",
        "zh": "试按 √ 键并留存关键帧，确认括号语法后派发第 3 段脚本",
    },
    {
        "t0": 34.0, "t1": 44.5, "script": 3, "kind": "HELPER",
        "call": "press_seq(q2_rest)  # 13 physical taps",
        "en": "Batch-tap 14400)+2^10= directly → 1,144 at ~1.3s/action",
        "zh": "沙盒连击 13 键输入 14400)+2^10= → 1,144，纯执行极速推进",
    },
    {
        "t0": 44.5, "t1": 47.5, "script": 3, "kind": "OCR",
        "call": "snapshot('q2_result') → ocr_text(s_q2)",
        "en": "Verify Q2 result = 1,144 offline via local Vision OCR ($0)",
        "zh": "离线 0 元 OCR 校验第 2 题结果 = 1,144 并回传文本",
    },
    {
        "t0": 47.5, "t1": 48.5, "script": 3, "kind": "TOUCH",
        "call": "tap(xy=KEYS['AC'], wait='instant')",
        "en": "Clear display before probing trigonometry angle mode",
        "zh": "清空算式，准备验证三角函数角度制",
    },
    {
        "t0": 48.5, "t1": 52.0, "script": 3, "kind": "HELPER",
        "call": "press_seq(['sin', '3', '0'])",
        "en": "Tap sin(30) → live preview shows 0.5 (confirms DEG mode)",
        "zh": "按键输入 sin(30) → 实时预览 0.5，确认当前为角度制 DEG",
    },
    {
        "t0": 52.0, "t1": 53.6, "script": 3, "kind": "CAMERA",
        "call": "snapshot('after_sin30') → ocr_text(...)",
        "en": "Register evidence frame & hand off cleanly to Script #4",
        "zh": "抓拍 sin(30)=0.5 证据帧并无缝接续第 4 段最终脚本",
    },
    {
        "t0": 53.6, "t1": 60.5, "script": 4, "kind": "HELPER",
        "call": "press_seq(['()', '×', '2', '5', '0', '+', 'ln'])",
        "en": "Continue tapping ×250+ln seamlessly from current expression",
        "zh": "直接续敲 ×250+ln，省去重输前半段算式",
    },
    {
        "t0": 60.5, "t1": 62.5, "script": 4, "kind": "DECISION",
        "call": "decision_ask(\"Does ln auto-insert '('?\")",
        "en": "Ultra-cheap Decision visual check ($0.0001, 0 output tokens)",
        "zh": "脚本内轻量决策模型视觉复核（$0.0001 · 0 输出 Token）",
    },
    {
        "t0": 62.5, "t1": 66.0, "script": 4, "kind": "HELPER",
        "call": "press_seq(['e', '^', '4', '()', '=']) → 129",
        "en": "Finish sin(30°)×250+ln(e^4) = 129 · 52 actions, 9 LLM images",
        "zh": "完成 sin(30°)×250+ln(e^4) = 129 · 全程 52 步仅看 9 图",
    },
]

COPY = {
    "en": {
        "brand_sub": "Live Pure-Touch Demo",
        "device_tag": "Pixel 8a · 2.5× Speed",
        "kpi1": "52 actions",
        "kpi2": "9 LLM imgs (-83%)",
        "kpi3": "1.39s/act",
        "right_title": "Synchronized Sandbox Steps",
        "script_fmt": lambda sc: f"Script #{sc} / 4",
        "step_fmt": lambda idx, n: f"Step {idx + 1} / {n}",
        "foot": "Full 3-pane interactive replay (with complete Python scripts) → showcase/index.html",
        "out_name": "demo_hero_en.webp",
    },
    "zh": {
        "brand_sub": "真机纯触控实录",
        "device_tag": "Pixel 8a · 2.5× 速览",
        "kpi1": "52 步动作",
        "kpi2": "仅看 9 图 (-83%)",
        "kpi3": "1.39s/步",
        "right_title": "同步沙盒执行步骤",
        "script_fmt": lambda sc: f"脚本 #{sc} / 4",
        "step_fmt": lambda idx, n: f"步骤 {idx + 1} / {n}",
        "foot": "完整三栏交互演示（含完整 Python 脚本与任意步骤跳转）→ showcase/index.html",
        "out_name": "demo_hero_zh.webp",
    },
}

# Colors (clean Apple/Linear/Vercel studio palette matching architecture_v53.svg)
C_BG = (248, 250, 252)
C_CARD = (255, 255, 255)
C_SUBTLE = (241, 245, 249)
C_BORDER = (226, 232, 240)
C_BORDER_STRONG = (203, 213, 225)
C_TEXT = (15, 23, 42)
C_TEXT_SEC = (71, 85, 105)
C_TEXT_MUTED = (100, 116, 139)
C_ACCENT = (37, 99, 235)
C_ACCENT_DARK = (29, 78, 216)
C_ACCENT_SOFT = (239, 246, 255)
C_ACCENT_BORDER = (191, 219, 254)
C_TEAL = (13, 148, 136)
C_TEAL_SOFT = (240, 253, 250)
C_TEAL_BORDER = (153, 246, 228)
C_OK = (21, 128, 61)
C_PHONE_FRAME = (24, 24, 27)
C_PHONE_EDGE = (52, 52, 58)


def load_fonts(lang: str) -> dict[str, ImageFont.FreeTypeFont]:
    sans_en = "/System/Library/Fonts/SFNS.ttf"
    sans_zh = "/System/Library/Fonts/Hiragino Sans GB.ttc"
    mono = "/System/Library/Fonts/SFNSMono.ttf"
    sans = sans_zh if lang == "zh" else sans_en
    # Hiragino Sans GB.ttc index 0 = W3, index 2 = W6 (bold)
    idx_bold = 2 if lang == "zh" else 0
    return {
        "brand": ImageFont.truetype(sans_en, 16 * S),
        "title": ImageFont.truetype(sans, 14 * S, index=idx_bold),
        "sub": ImageFont.truetype(sans, 11 * S, index=0),
        "pill": ImageFont.truetype(sans, 11 * S, index=idx_bold),
        "mono_sm": ImageFont.truetype(mono, 11 * S),
        "mono_badge": ImageFont.truetype(mono, 10 * S),
        "mono_call": ImageFont.truetype(mono, 12.5 * S),
        "desc": ImageFont.truetype(sans, 12 * S, index=0),
        "foot": ImageFont.truetype(sans, 11 * S, index=0),
    }


def draw_rounded_mask(w: int, h: int, r: int) -> Image.Image:
    mask = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle([0, 0, w - 1, h - 1], radius=r, fill=255)
    return mask


def draw_pill(
    d: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: tuple[int, int, int],
    outline: tuple[int, int, int],
    ink: tuple[int, int, int],
    pad_x: int = 10 * S,
    h: int = 24 * S,
    radius: int | None = None,
) -> int:
    bbox = d.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    pw = tw + pad_x * 2
    r = radius if radius is not None else h // 2
    d.rounded_rectangle([x, y, x + pw, y + h], radius=r, fill=fill, outline=outline, width=S)
    tx = x + pad_x
    ty = y + (h - th) // 2 - bbox[1]
    d.text((tx, ty), text, font=font, fill=ink)
    return pw


def fmt_mmss(sec: float) -> str:
    s = max(0, int(sec))
    return f"{s // 60:02d}:{s % 60:02d}"


def active_step_index(t_vid: float) -> int:
    idx = 0
    for i, st in enumerate(STEPS):
        if t_vid >= st["t0"]:
            idx = i
    return idx


def render_language(
    lang: str,
    speed: float = SPEED,
    fps: int = FPS,
    out_dir: Path = ASSETS_DIR,
    suffix: str = "",
) -> Path:
    cfg = dict(COPY[lang])
    if abs(speed - 1.0) < 1e-6:
        cfg["device_tag"] = "Pixel 8a · 1× Real-Time" if lang == "en" else "Pixel 8a · 1× 原速"
    else:
        cfg["device_tag"] = f"Pixel 8a · {speed:g}× Speed" if lang == "en" else f"Pixel 8a · {speed:g}× 速览"
    fonts = load_fonts(lang)

    cap = cv2.VideoCapture(str(VIDEO_PATH))
    if not cap.isOpened():
        raise RuntimeError(f"Cannot open {VIDEO_PATH}")

    # Pre-build phone screen corner mask (178x396 = crisp 9:20 aspect with generous bottom clearance for progress bar)
    phone_w, phone_h = 178 * S, 396 * S
    screen_mask = draw_rounded_mask(phone_w, phone_h, 15 * S)

    # Timeline sampling
    active_out_s = (T_END - T_START) / speed
    n_active = int(round(active_out_s * fps))
    n_hold = int(round(HOLD_END_S * fps))
    total_frames = n_active + n_hold

    # Layout constants (all scaled by S)
    pad = 14 * S
    header_h = 52 * S
    left_w = 242 * S
    gap = 14 * S
    right_x = pad + left_w + gap
    right_w = W - right_x - pad
    body_y = header_h + 12 * S
    body_h = H - body_y - pad

    # Step viewport inside right card
    rhead_h = 40 * S
    rfoot_h = 30 * S
    list_y0 = body_y + rhead_h + 6 * S
    list_h = body_h - rhead_h - rfoot_h - 12 * S
    row_h = 56 * S
    row_gap = 6 * S
    row_pitch = row_h + row_gap
    total_list_h = len(STEPS) * row_pitch - row_gap
    max_scroll = max(0, total_list_h - list_h)

    scroll_y = 0.0
    frames_out: list[Image.Image] = []
    preview_idxs = {0, n_active // 3, (2 * n_active) // 3, n_active - 1}
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)

    for fi in range(total_frames):
        t_vid = min(T_END, T_START + (min(fi, n_active - 1) / fps) * speed)
        st_idx = active_step_index(t_vid)
        cur_step = STEPS[st_idx]

        # Smooth eased vertical scroll so active step stays comfortably in upper-middle band
        target_scroll = max(0.0, min(float(max_scroll), st_idx * row_pitch - list_h * 0.34))
        if fi == 0:
            scroll_y = target_scroll
        else:
            scroll_y += (target_scroll - scroll_y) * 0.28

        # Read exact video frame
        cap.set(cv2.CAP_PROP_POS_MSEC, t_vid * 1000.0)
        ok, bgr = cap.read()
        if not ok:
            cap.set(cv2.CAP_PROP_POS_MSEC, (T_END - 0.1) * 1000.0)
            ok, bgr = cap.read()
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        phone_img = Image.fromarray(rgb).resize((phone_w, phone_h), Image.Resampling.LANCZOS)

        # Base canvas
        img = Image.new("RGB", (W, H), C_BG)
        d = ImageDraw.Draw(img)

        # Subtle top header bar
        d.rectangle([0, 0, W, header_h], fill=C_CARD)
        d.line([0, header_h, W, header_h], fill=C_BORDER, width=S)

        # Brand mark + title
        bx, by = pad, (header_h - 28 * S) // 2
        d.rounded_rectangle([bx, by, bx + 28 * S, by + 28 * S], radius=7 * S, fill=C_TEXT)
        tb = d.textbbox((0, 0), "T", font=fonts["brand"])
        d.text((bx + (28 * S - (tb[2] - tb[0])) // 2, by + (28 * S - (tb[3] - tb[1])) // 2 - tb[1]), "T", font=fonts["brand"], fill=C_CARD)

        tx = bx + 38 * S
        t_title = f"Toco  ·  {cfg['brand_sub']}"
        tb2 = d.textbbox((0, 0), t_title, font=fonts["title"])
        d.text((tx, (header_h - (tb2[3] - tb2[1])) // 2 - tb2[1] - 1 * S), t_title, font=fonts["title"], fill=C_TEXT)
        title_end = tx + (tb2[2] - tb2[0]) + 12 * S
        tag_font = fonts["pill"] if lang == "zh" else fonts["mono_sm"]
        draw_pill(d, title_end, (header_h - 22 * S) // 2, cfg["device_tag"], tag_font, C_SUBTLE, C_BORDER, C_TEXT_SEC, pad_x=8 * S, h=22 * S)

        # Right-aligned KPI pills in header
        kpis = [
            (cfg["kpi1"], C_SUBTLE, C_BORDER, C_TEXT),
            (cfg["kpi2"], C_ACCENT_SOFT, C_ACCENT_BORDER, C_ACCENT_DARK),
            (cfg["kpi3"], C_TEAL_SOFT, C_TEAL_BORDER, C_TEAL),
        ]
        # Measure total width to right-align cleanly
        kpi_ws = []
        for txt, _, _, _ in kpis:
            bb = d.textbbox((0, 0), txt, font=fonts["pill"])
            kpi_ws.append((bb[2] - bb[0]) + 18 * S)
        kx = W - pad - sum(kpi_ws) - 8 * S * (len(kpis) - 1)
        for (txt, fl, ol, ink), kw in zip(kpis, kpi_ws):
            draw_pill(d, kx, (header_h - 24 * S) // 2, txt, fonts["pill"], fl, ol, ink, pad_x=9 * S, h=24 * S)
            kx += kw + 8 * S

        # ==================== LEFT COLUMN: PHONE STAGE ====================
        d.rounded_rectangle([pad, body_y, pad + left_w, body_y + body_h], radius=14 * S, fill=C_CARD, outline=C_BORDER, width=S)
        # Subtle inner stage backdrop
        d.rounded_rectangle([pad + 8 * S, body_y + 8 * S, pad + left_w - 8 * S, body_y + body_h - 36 * S], radius=10 * S, fill=C_SUBTLE)

        # Phone bezel centered inside left stage
        bez_pad = 6 * S
        bez_w = phone_w + bez_pad * 2
        bez_h = phone_h + bez_pad * 2
        bez_x = pad + (left_w - bez_w) // 2
        bez_y = body_y + 15 * S
        # Soft drop shadow under phone
        d.rounded_rectangle([bez_x + 2 * S, bez_y + 5 * S, bez_x + bez_w + 2 * S, bez_y + bez_h + 5 * S], radius=21 * S, fill=(215, 223, 234))
        d.rounded_rectangle([bez_x, bez_y, bez_x + bez_w, bez_y + bez_h], radius=20 * S, fill=C_PHONE_FRAME, outline=C_PHONE_EDGE, width=S)
        img.paste(phone_img, (bez_x + bez_pad, bez_y + bez_pad), screen_mask)

        # Clean playback progress bar & right-aligned timer tucked neatly below phone
        prog_y = body_y + body_h - 18 * S
        t_str = f"{fmt_mmss(t_vid - T_START)} / {fmt_mmss(T_END - T_START)}"
        tbb = d.textbbox((0, 0), t_str, font=fonts["mono_sm"])
        tw = tbb[2] - tbb[0]
        t_x = pad + left_w - 14 * S - tw
        prog_x0 = pad + 14 * S
        prog_x1 = t_x - 10 * S
        frac = max(0.0, min(1.0, (t_vid - T_START) / (T_END - T_START)))
        d.rounded_rectangle([prog_x0, prog_y - 2 * S, prog_x1, prog_y + 2 * S], radius=2 * S, fill=C_BORDER_STRONG)
        fill_x = prog_x0 + max(4 * S, int((prog_x1 - prog_x0) * frac))
        d.rounded_rectangle([prog_x0, prog_y - 2 * S, fill_x, prog_y + 2 * S], radius=2 * S, fill=C_ACCENT)
        d.text((t_x, prog_y - (tbb[3] - tbb[1]) // 2 - tbb[1]), t_str, font=fonts["mono_sm"], fill=C_TEXT_MUTED)

        # ==================== RIGHT COLUMN: SYNCHRONIZED STEPS ====================
        d.rounded_rectangle([right_x, body_y, right_x + right_w, body_y + body_h], radius=14 * S, fill=C_CARD, outline=C_BORDER, width=S)
        # Right header
        d.line([right_x, body_y + rhead_h, right_x + right_w, body_y + rhead_h], fill=C_BORDER, width=S)
        # Blue live dot
        dot_x, dot_y = right_x + 14 * S, body_y + rhead_h // 2
        d.ellipse([dot_x - 3.5 * S, dot_y - 3.5 * S, dot_x + 3.5 * S, dot_y + 3.5 * S], fill=C_ACCENT)
        rtb = d.textbbox((0, 0), cfg["right_title"], font=fonts["title"])
        d.text((dot_x + 10 * S, body_y + (rhead_h - (rtb[3] - rtb[1])) // 2 - rtb[1]), cfg["right_title"], font=fonts["title"], fill=C_TEXT)

        # Right-side script & step pills (use CJK-capable font for ZH)
        pill_f = fonts["pill"] if lang == "zh" else fonts["mono_sm"]
        sc_txt = cfg["script_fmt"](cur_step["script"])
        st_txt = cfg["step_fmt"](st_idx, len(STEPS))
        bb_st = d.textbbox((0, 0), st_txt, font=pill_f)
        st_pw = (bb_st[2] - bb_st[0]) + 16 * S
        bb_sc = d.textbbox((0, 0), sc_txt, font=pill_f)
        sc_pw = (bb_sc[2] - bb_sc[0]) + 16 * S
        st_px = right_x + right_w - 14 * S - st_pw
        sc_px = st_px - 8 * S - sc_pw
        draw_pill(d, sc_px, body_y + (rhead_h - 22 * S) // 2, sc_txt, pill_f, C_ACCENT_SOFT, C_ACCENT_BORDER, C_ACCENT_DARK, pad_x=8 * S, h=22 * S)
        draw_pill(d, st_px, body_y + (rhead_h - 22 * S) // 2, st_txt, pill_f, C_SUBTLE, C_BORDER, C_TEXT_SEC, pad_x=8 * S, h=22 * S)

        # Render clipped step list onto a dedicated layer so vertical scrolling clips cleanly
        list_layer = Image.new("RGB", (right_w - 20 * S, list_h), C_CARD)
        ld = ImageDraw.Draw(list_layer)
        lw = list_layer.width

        for i, st in enumerate(STEPS):
            ry = int(round(i * row_pitch - scroll_y))
            if ry + row_h < 0 or ry > list_h:
                continue
            is_active = (i == st_idx)
            is_past = (i < st_idx)

            if is_active:
                ld.rounded_rectangle([0, ry, lw - 1, ry + row_h], radius=8 * S, fill=C_ACCENT_SOFT, outline=C_ACCENT_BORDER, width=S)
                # Left cobalt bar
                ld.rounded_rectangle([0, ry + 4 * S, 3.5 * S, ry + row_h - 4 * S], radius=2 * S, fill=C_ACCENT)
            else:
                bg_row = (251, 252, 254) if is_past else C_CARD
                ld.rounded_rectangle([0, ry, lw - 1, ry + row_h], radius=8 * S, fill=bg_row, outline=C_BORDER, width=S)

            # Timestamp / Checkmark column
            ts_str = fmt_mmss(st["t0"] - T_START)
            ts_ink = C_ACCENT_DARK if is_active else C_TEXT_MUTED
            ts_bb = ld.textbbox((0, 0), ts_str, font=fonts["mono_sm"])
            ld.text((12 * S, ry + 11 * S - ts_bb[1]), ts_str, font=fonts["mono_sm"], fill=ts_ink)

            if is_past:
                ld.text((18 * S, ry + 33 * S), "✓", font=fonts["mono_sm"], fill=C_OK)
            elif is_active:
                ld.ellipse([21 * S, ry + 37 * S, 27 * S, ry + 43 * S], fill=C_ACCENT)

            # Badge pill
            bx0 = 58 * S
            kind = st["kind"]
            if is_active:
                b_fill, b_out, b_ink = C_CARD, C_ACCENT_BORDER, C_ACCENT_DARK
            elif kind == "DECISION":
                b_fill, b_out, b_ink = C_ACCENT_SOFT, C_ACCENT_BORDER, C_ACCENT_DARK
            elif kind == "OCR":
                b_fill, b_out, b_ink = C_TEAL_SOFT, C_TEAL_BORDER, C_TEAL
            else:
                b_fill, b_out, b_ink = C_SUBTLE, C_BORDER, C_TEXT_SEC
            bw = draw_pill(ld, bx0, ry + 8 * S, kind, fonts["mono_badge"], b_fill, b_out, b_ink, pad_x=6 * S, h=18 * S, radius=4 * S)

            # Raw primitive call
            call_x = bx0 + bw + 8 * S
            call_ink = C_TEXT if not is_past else C_TEXT_SEC
            cbb = ld.textbbox((0, 0), st["call"], font=fonts["mono_call"])
            ld.text((call_x, ry + 10 * S - cbb[1]), st["call"], font=fonts["mono_call"], fill=call_ink)

            # Human description (Line 2)
            desc = st[lang]
            desc_ink = C_TEXT_SEC if is_active else C_TEXT_MUTED
            dbb = ld.textbbox((0, 0), desc, font=fonts["desc"])
            ld.text((bx0, ry + 34 * S - dbb[1]), desc, font=fonts["desc"], fill=desc_ink)

        img.paste(list_layer, (right_x + 10 * S, list_y0))

        # Right footer strip
        fy = body_y + body_h - rfoot_h
        d.line([right_x, fy, right_x + right_w, fy], fill=C_BORDER, width=S)
        fbb = d.textbbox((0, 0), cfg["foot"], font=fonts["foot"])
        d.text((right_x + 14 * S, fy + (rfoot_h - (fbb[3] - fbb[1])) // 2 - fbb[1]), cfg["foot"], font=fonts["foot"], fill=C_TEXT_MUTED)

        # Downscale supersampled 2x frame cleanly to 920x540
        out_frame = img.resize((OUT_W, OUT_H), Image.Resampling.LANCZOS)
        frames_out.append(out_frame)
        if fi in preview_idxs:
            out_frame.save(PREVIEW_DIR / f"preview_{lang}_{fi:03d}.png")

    cap.release()

    out_name = cfg["out_name"]
    if suffix:
        out_name = out_name.replace(".webp", f"{suffix}.webp")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / out_name
    frame_ms = int(round(1000 / fps))
    frames_out[0].save(
        out_path,
        format="WEBP",
        save_all=True,
        append_images=frames_out[1:],
        duration=frame_ms,
        loop=0,
        quality=82,
        method=4,
    )
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"[{lang}] Saved {out_path} ({len(frames_out)} frames, {len(frames_out)/fps:.1f}s, {size_mb:.2f} MB)")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--speed", type=float, default=SPEED)
    parser.add_argument("--fps", type=int, default=FPS)
    parser.add_argument("--out-dir", type=Path, default=ASSETS_DIR)
    parser.add_argument("--suffix", type=str, default="")
    parser.add_argument("--langs", nargs="+", default=["en", "zh"])
    args = parser.parse_args()
    for lang in args.langs:
        render_language(lang, speed=args.speed, fps=args.fps, out_dir=args.out_dir, suffix=args.suffix)


if __name__ == "__main__":
    main()
