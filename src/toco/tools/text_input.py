"""Pluggable text input strategies with explicit model-controlled `method` switch.

Backed by `docs/09-输入法剪贴板刷新实测.md`:
- `gboard_chip` (also default for `clipboard`): LAN HTTP write -> wait for Gboard suggestion strip
  refresh (~350ms, above 267ms empirical max) -> Decision-1 visual locate centered Gboard toolbar
  clipboard pill (guarding against Android's far-left floating clipboard bubble) -> pure touch tap.
- `clipboard_ctrl_v`: LAN HTTP write -> ACK -> ADB `Ctrl+V` / `KEYCODE_PASTE` (works even when soft
  keyboard is hidden or non-Gboard IME is active).
- `typing`: reserved interface for simulated keystroke / HID typing (not enabled in M0).

Tools NEVER silently switch strategies behind the agent's back.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import threading
import time
from typing import Any, Literal, Protocol

from PIL import Image, ImageChops

from toco.core.coords import norm_box_to_pixel, norm_to_pixel, pixel_to_norm
from toco.core.types import A3Spec, Locator, NotImplementedStrategyError, TocoValidationError
from toco.devices.base import DeviceDriver
from toco.models.gateway import DECISION1_INPUT_PRICE_PER_MILLION, DecisionClient
from toco.storage.media import MediaStore
from toco.tools.judge import draw_crosshair_marker
from toco.tools.locate import LocatorRegistry, _parse_noul, img_part
from toco.tools.recorder import RunRecorder

TextInputMethod = Literal["gboard_chip", "clipboard_ctrl_v", "clipboard", "typing"]


def format_gboard_chip_preview(text: str, *, max_chars: int = 12) -> str:
    """Format the visible first-line preview Gboard renders inside its top clipboard suggestion pill."""
    for raw_line in text.splitlines():
        cleaned = raw_line.strip()
        if cleaned:
            return cleaned[:max_chars]
    return text.strip()[:max_chars]


def build_gboard_chip_locator(text: str) -> Locator:
    """Build a high-precision A3 visual locator targeting Gboard's centered top clipboard pill."""
    preview = format_gboard_chip_preview(text)
    if preview:
        va = (
            f"Gboard 输入法键盘顶部工具栏正中央的圆角胶囊建议条，"
            f"左侧带剪贴板小图标并显示刚复制的文本「{preview}」"
        )
    else:
        va = "Gboard 输入法键盘顶部工具栏正中央带剪贴板小图标的圆角胶囊建议条"
    return Locator(
        kind="vision",
        a3=A3Spec(
            visual_appearance=va,
            relative_anchor=(
                "位于屏幕下半部软键盘第一排字母键（q w e r t y u i o p）正上方、"
                "工具栏左侧四格菜单图标与右侧麦克风图标之间的正中央"
                "（注意：不是键盘上方最左侧悬浮的浅灰紫色系统剪贴板小气泡）"
            ),
            click_target_hint="Gboard 顶部工具栏正中央剪贴板建议胶囊按钮中心",
        ),
    )


def is_valid_gboard_chip_point(point_norm: list[float] | None) -> bool:
    """Sanity guard rejecting Android's far-left floating clipboard editor bubble and top app chrome."""
    if not point_norm or len(point_norm) != 2:
        return False
    nx, ny = float(point_norm[0]), float(point_norm[1])
    # Gboard centered toolbar pill sits horizontally centered (180..820) and in lower 65% of screen (ny >= 350).
    # Android 17's floating clipboard toast bubble `[📋 >]` sits at far left (nx < 180).
    return 180.0 <= nx <= 820.0 and 350.0 <= ny <= 920.0


def find_clipboard_diff_candidate(
    before: Image.Image,
    after: Image.Image,
    *,
    pixel_threshold: int = 22,
) -> list[float] | None:
    """Detect a compact newly-refreshed Gboard clipboard pill via pre/post clipboard frame diff.

    Completely device- and keyboard-height-agnostic (zero hardcoded coordinates): searches the
    generic central lower zone `[180..820] x [350..920]` (excluding Android's far-left floating
    clipboard bubble) and returns `[nx, ny]` only when pixel changes form a clean single horizontal
    toolbar strip (rejecting full-screen transitions, animations, and identical frames).
    """
    if before.size != after.size:
        return None
    w, h = before.size
    if w < 100 or h < 100:
        return None

    roi_box = norm_box_to_pixel([180.0, 350.0, 820.0, 920.0], (w, h))
    rw = max(1, roi_box[2] - roi_box[0])
    rh = max(1, roi_box[3] - roi_box[1])

    tw = 160
    th = max(32, int(round(tw * (rh / float(rw)))))
    a = before.crop(tuple(roi_box)).convert("RGB").resize((tw, th), Image.Resampling.BILINEAR)
    b = after.crop(tuple(roi_box)).convert("RGB").resize((tw, th), Image.Resampling.BILINEAR)
    diff = ImageChops.difference(a, b)
    pixels = list(diff.get_flattened_data() if hasattr(diff, "get_flattened_data") else diff.getdata())

    pts: list[tuple[int, int]] = []
    row_counts = [0] * th
    for idx, px in enumerate(pixels):
        if max(px) > pixel_threshold:
            yy, xx = divmod(idx, tw)
            pts.append((xx, yy))
            row_counts[yy] += 1

    total_px = tw * th
    changed_ratio = len(pts) / float(max(1, total_px))
    if changed_ratio < 0.002 or changed_ratio > 0.28:
        return None

    # Locate the densest horizontal strip (sliding vertical window ~6% of ROI height)
    win_half = max(3, int(round(th * 0.04)))
    best_y = 0
    best_score = -1
    for y in range(th):
        lo = max(0, y - win_half)
        hi = min(th, y + win_half + 1)
        sc = sum(row_counts[lo:hi])
        if sc > best_score:
            best_score = sc
            best_y = y

    band_half = max(6, int(round(th * 0.11)))
    band_pts = [(x, y) for x, y in pts if abs(y - best_y) <= band_half]
    if len(band_pts) < 12 or (len(band_pts) / float(len(pts))) < 0.60:
        return None

    xs = [p[0] for p in band_pts]
    ys = [p[1] for p in band_pts]
    bw_frac = (max(xs) - min(xs) + 1) / float(tw)
    bh_frac = (max(ys) - min(ys) + 1) / float(th)
    if not (0.04 <= bw_frac <= 0.94 and 0.012 <= bh_frac <= 0.28):
        return None

    cx_roi = sum(xs) / float(len(xs))
    cy_roi = sum(ys) / float(len(ys))
    abs_x = int(round(roi_box[0] + (cx_roi / float(tw)) * rw))
    abs_y = int(round(roi_box[1] + (cy_roi / float(th)) * rh))
    abs_x = max(0, min(w - 1, abs_x))
    abs_y = max(0, min(h - 1, abs_y))
    nx, ny = pixel_to_norm(abs_x, abs_y, (w, h))
    if not is_valid_gboard_chip_point([nx, ny]):
        return None
    return [nx, ny]


def verify_gboard_chip_candidate(
    client: DecisionClient,
    frame: Image.Image,
    point_norm: list[float],
    preview: str,
    *,
    tier_label: str,
    media: MediaStore | None = None,
    recorder: RunRecorder | None = None,
    model: str = "gemini-decision-1",
    threshold: float = 0.65,
) -> dict[str, Any]:
    """Single ultra-fast (~200ms) cropped Decision-1 check confirming a candidate sits on the Gboard pill."""
    nx, ny = float(point_norm[0]), float(point_norm[1])
    px, py = norm_to_pixel(nx, ny, frame.size)
    strip_norm = [
        max(0.0, nx - 340.0),
        max(0.0, ny - 75.0),
        min(1000.0, nx + 340.0),
        min(1000.0, ny + 75.0),
    ]
    box_px = norm_box_to_pixel(strip_norm, frame.size)
    crop = frame.crop(tuple(box_px)).convert("RGB")
    bw, bh = crop.size
    longest = max(bw, bh, 1)
    if longest < 720:
        up = 720.0 / float(longest)
        crop = crop.resize((max(1, round(bw * up)), max(1, round(bh * up))), Image.Resampling.LANCZOS)
    else:
        up = 1.0
    lx = max(0, min(crop.size[0] - 1, int(round((px - box_px[0]) * up))))
    ly = max(0, min(crop.size[1] - 1, int(round((py - box_px[1]) * up))))
    marked_crop = draw_crosshair_marker(crop, (lx, ly), radius=20)

    mark_id: str | None = None
    if media is not None:
        mark_id, _, _ = media.save_image(marked_crop, tag=f"gboard_{tier_label}")

    if preview:
        question = (
            f"图中洋红色空心十字准星的黄色圆心标出了待点击位置。"
            f"请严格判断：该黄色圆心是否准确落在 Gboard 键盘顶部工具栏居中显示刚复制文本「{preview}」的圆角剪贴板建议胶囊按钮内部"
            f"（注意：不是最左侧悬浮的系统剪贴板小气泡，也不是下方普通字母键）？"
        )
    else:
        question = (
            "图中洋红色空心十字准星的黄色圆心标出了待点击位置。"
            "请严格判断：该黄色圆心是否准确落在 Gboard 键盘顶部工具栏居中带剪贴板图标的圆角建议胶囊按钮内部"
            "（不是最左侧悬浮气泡，也不是普通字母键）？"
        )

    def _exec() -> dict[str, Any]:
        res = client.create_decision(
            {
                "model": model,
                "input": [img_part(marked_crop, "medium")],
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
        verified = bool(api_ok and score is not None and score >= float(threshold))
        return {
            "api_ok": api_ok,
            "verified": verified,
            "score": round(float(score), 4) if score is not None else None,
            "confidence": round(float(conf), 4) if conf is not None else None,
            "cost_usd": round(cost, 6),
            "latency_ms": round(lat, 2),
            "point_px": [px, py],
            "point_norm": [round(nx, 1), round(ny, 1)],
            "marked_media_id": mark_id,
        }

    if recorder is None:
        return _exec()
    with recorder.span(
        kind="substep",
        name=f"gboard.{tier_label}",
        input_data={"point_norm": [round(nx, 1), round(ny, 1)], "preview": preview, "threshold": threshold},
    ) as sp:
        out = _exec()
        sp.status = "ok" if out["verified"] else ("error" if not out["api_ok"] else "not_found")
        sp.summary = f"Gboard {tier_label} {'命中' if out['verified'] else '未命中'} (score={out['score']})"
        sp.output = out
        if mark_id:
            sp.artifacts = {"verify_mark_id": mark_id}
        return out


@dataclass
class TextInputContext:
    driver: DeviceDriver
    locators: LocatorRegistry
    media: MediaStore | None = None
    recorder: RunRecorder | None = None
    decision_client: DecisionClient | None = None
    decision_model: str = "gemini-decision-1"
    pre_clipboard_frame: Image.Image | None = None


@dataclass
class TextInputOutcome:
    ok: bool
    status: Literal["ok", "not_found", "error"]
    method: str
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[str, str] = field(default_factory=dict)
    error_code: str | None = None


class TextInputStrategy(Protocol):
    name: str

    def input_text(
        self,
        ctx: TextInputContext,
        text: str,
        *,
        clear_first: bool = False,
        press_enter: bool = False,
    ) -> TextInputOutcome: ...


class GboardChipStrategy:
    """Pure-touch clipboard paste via Gboard's dynamically refreshed top suggestion pill.

    Empirical basis (`docs/09-输入法剪贴板刷新实测.md`):
    - Gboard refreshes top suggestion pill in 77-267 ms (median 117 ms) after `setPrimaryClip` ACK.
    - Works with 5/5 exact character match across ASCII, Chinese, emoji, multiline, and URLs.
    - Pure touch + LAN HTTP: works in apps that ignore hardware `Ctrl+V` and maps cleanly to ESP32 HID.
    """

    name = "gboard_chip"

    def __init__(
        self,
        *,
        refresh_wait_s: float = 0.35,
        retry_wait_s: float = 0.30,
        max_locate_attempts: int = 2,
        fast_verify_threshold: float = 0.65,
    ):
        self.refresh_wait_s = max(0.0, float(refresh_wait_s))
        self.retry_wait_s = max(0.0, float(retry_wait_s))
        self.max_locate_attempts = max(1, int(max_locate_attempts))
        self.fast_verify_threshold = float(fast_verify_threshold)
        self._cache_lock = threading.Lock()
        # Zero-hardcode session-level anchor cache keyed by screen orientation ("portrait" | "landscape")
        self._cached_anchors: dict[str, list[float]] = {}

    def get_cached_anchor(self, orientation: str) -> list[float] | None:
        with self._cache_lock:
            pt = self._cached_anchors.get(orientation)
            return list(pt) if pt is not None else None

    def set_cached_anchor(self, orientation: str, point_norm: list[float]) -> None:
        with self._cache_lock:
            self._cached_anchors[orientation] = [round(float(point_norm[0]), 1), round(float(point_norm[1]), 1)]

    def clear_cached_anchors(self) -> None:
        with self._cache_lock:
            self._cached_anchors.clear()

    def input_text(
        self,
        ctx: TextInputContext,
        text: str,
        *,
        clear_first: bool = False,
        press_enter: bool = False,
    ) -> TextInputOutcome:
        ime_visible = ctx.driver.is_ime_visible()
        ack = ctx.driver.set_clipboard(text)

        if clear_first:
            ctx.driver.select_all_and_delete()
            time.sleep(0.08)

        if self.refresh_wait_s > 0:
            time.sleep(self.refresh_wait_s)

        chip_locator = build_gboard_chip_locator(text)
        preview = format_gboard_chip_preview(text)
        attempts_trace: list[dict[str, Any]] = []
        artifacts: dict[str, str] = {}
        chosen_px: list[int] | None = None
        chosen_norm: list[float] | None = None
        chosen_conf: float | None = None
        strategy_tier = "full_locate_fallback"
        locate_cost = 0.0

        first_frame = ctx.driver.screenshot()
        orient = "landscape" if first_frame.size[0] > first_frame.size[1] else "portrait"
        if ctx.media is not None:
            fid1, _, _ = ctx.media.save_image(first_frame, tag="gboard_chip_a1")
            artifacts["gboard_chip_frame_1_id"] = fid1

        tried_cached_norm: list[float] | None = None

        # Tier 1: Zero-hardcode session hot-anchor + single ultra-fast (~200ms) local Decision-1 verify
        cached_norm = self.get_cached_anchor(orient)
        if ctx.decision_client is not None and cached_norm is not None:
            tried_cached_norm = cached_norm
            v1 = verify_gboard_chip_candidate(
                ctx.decision_client,
                first_frame,
                cached_norm,
                preview,
                tier_label="cached_anchor_verify",
                media=ctx.media,
                recorder=ctx.recorder,
                model=ctx.decision_model,
                threshold=self.fast_verify_threshold,
            )
            locate_cost += float(v1.get("cost_usd", 0.0))
            if v1.get("marked_media_id"):
                artifacts["gboard_fast_verify_id"] = v1["marked_media_id"]
            attempts_trace.append(
                {
                    "attempt": 0,
                    "tier": "cached_anchor_verify",
                    "found": bool(v1.get("verified")),
                    "point_norm": v1.get("point_norm"),
                    "point_px": v1.get("point_px"),
                    "confidence": v1.get("score"),
                    "valid_gboard_toolbar_zone": bool(v1.get("verified")),
                }
            )
            if v1.get("verified") and v1.get("point_px") is not None:
                chosen_px = v1["point_px"]
                chosen_norm = v1["point_norm"]
                chosen_conf = v1.get("score")
                strategy_tier = "cached_anchor_verify"

        # Tier 2: Pre/post clipboard frame-diff candidate + single fast local verify (works on cold start & new heights!)
        if chosen_px is None and ctx.decision_client is not None and ctx.pre_clipboard_frame is not None:
            diff_norm = find_clipboard_diff_candidate(ctx.pre_clipboard_frame, first_frame)
            if diff_norm is not None:
                same_as_failed_cache = (
                    tried_cached_norm is not None
                    and abs(diff_norm[0] - tried_cached_norm[0]) < 25.0
                    and abs(diff_norm[1] - tried_cached_norm[1]) < 20.0
                )
                if not same_as_failed_cache:
                    v2 = verify_gboard_chip_candidate(
                        ctx.decision_client,
                        first_frame,
                        diff_norm,
                        preview,
                        tier_label="clipboard_diff_verify",
                        media=ctx.media,
                        recorder=ctx.recorder,
                        model=ctx.decision_model,
                        threshold=self.fast_verify_threshold,
                    )
                    locate_cost += float(v2.get("cost_usd", 0.0))
                    if v2.get("marked_media_id"):
                        artifacts["gboard_diff_verify_id"] = v2["marked_media_id"]
                    attempts_trace.append(
                        {
                            "attempt": 0,
                            "tier": "clipboard_diff_verify",
                            "found": bool(v2.get("verified")),
                            "point_norm": v2.get("point_norm"),
                            "point_px": v2.get("point_px"),
                            "confidence": v2.get("score"),
                            "valid_gboard_toolbar_zone": bool(v2.get("verified")),
                        }
                    )
                    if v2.get("verified") and v2.get("point_px") is not None:
                        chosen_px = v2["point_px"]
                        chosen_norm = v2["point_norm"]
                        chosen_conf = v2.get("score")
                        strategy_tier = "clipboard_diff_verify"
                        self.set_cached_anchor(orient, chosen_norm)

        # Tier 3: Full 2-stage Decision-1 locate fallback (guarantees recovery across any layout/animation)
        if chosen_px is None:
            for attempt in range(1, self.max_locate_attempts + 1):
                if attempt == 1:
                    frame = first_frame
                else:
                    frame = ctx.driver.screenshot()
                    if ctx.media is not None:
                        fid, _, _ = ctx.media.save_image(frame, tag=f"gboard_chip_a{attempt}")
                        artifacts[f"gboard_chip_frame_{attempt}_id"] = fid
                loc = ctx.locators.locate(frame, chip_locator, recorder=ctx.recorder, media=ctx.media)
                locate_cost += loc.cost_usd
                artifacts.update(loc.artifacts)
                valid_zone = loc.found and is_valid_gboard_chip_point(loc.point_norm)
                attempts_trace.append(
                    {
                        "attempt": attempt,
                        "tier": "full_locate_fallback",
                        "found": loc.found,
                        "point_norm": loc.point_norm,
                        "point_px": loc.point_px,
                        "confidence": loc.confidence,
                        "valid_gboard_toolbar_zone": valid_zone,
                    }
                )
                if valid_zone and loc.point_px is not None and loc.point_norm is not None:
                    chosen_px = loc.point_px
                    chosen_norm = loc.point_norm
                    chosen_conf = loc.confidence
                    strategy_tier = "full_locate_fallback"
                    self.set_cached_anchor(orient, chosen_norm)
                    break
                if attempt < self.max_locate_attempts and self.retry_wait_s > 0:
                    time.sleep(self.retry_wait_s)

        if chosen_px is None:
            return TextInputOutcome(
                ok=False,
                status="not_found",
                method=self.name,
                error_code="gboard_chip_not_found",
                summary=(
                    "已写入剪贴板，但未在 Gboard 顶部工具栏检测到有效剪贴板建议条"
                    "（请确认输入框已聚焦且 Gboard 键盘已展开，或显式改用 method='clipboard_ctrl_v'）。"
                ),
                data={
                    "method": self.name,
                    "preview": preview,
                    "length": len(text),
                    "ime_visible": ime_visible,
                    "clipboard_ack": ack,
                    "locate_attempts": attempts_trace,
                    "locate_cost_usd": round(locate_cost, 6),
                },
                artifacts=artifacts,
            )

        ctx.driver.tap(chosen_px[0], chosen_px[1])
        time.sleep(0.12)
        if press_enter:
            ctx.driver.press_key("enter")

        return TextInputOutcome(
            ok=True,
            status="ok",
            method=self.name,
            summary=f"已通过 Gboard 剪贴板建议条点击粘贴 {len(text)} 字符（norm={chosen_norm}, tier={strategy_tier}）",
            data={
                "method": self.name,
                "strategy_tier": strategy_tier,
                "preview": preview,
                "length": len(text),
                "ime_visible": ime_visible,
                "clear_first": clear_first,
                "press_enter": press_enter,
                "chip_point_norm": chosen_norm,
                "chip_point_px": chosen_px,
                "chip_confidence": chosen_conf,
                "locate_attempts": attempts_trace,
                "locate_cost_usd": round(locate_cost, 6),
                "clipboard_ack": ack,
            },
            artifacts=artifacts,
        )


class ClipboardCtrlVStrategy:
    """Fast clipboard paste via LAN HTTP bridge + Ctrl+V / KEYCODE_PASTE."""

    name = "clipboard_ctrl_v"

    def input_text(
        self,
        ctx: TextInputContext,
        text: str,
        *,
        clear_first: bool = False,
        press_enter: bool = False,
    ) -> TextInputOutcome:
        ack = ctx.driver.set_clipboard(text)
        if clear_first:
            ctx.driver.select_all_and_delete()
            time.sleep(0.08)
        time.sleep(0.05)
        ctx.driver.paste()
        if press_enter:
            time.sleep(0.08)
            ctx.driver.press_key("enter")
        return TextInputOutcome(
            ok=True,
            status="ok",
            method=self.name,
            summary=f"已通过剪贴板 + Ctrl+V 粘贴 {len(text)} 字符",
            data={
                "method": self.name,
                "length": len(text),
                "clear_first": clear_first,
                "press_enter": press_enter,
                "clipboard_ack": ack,
            },
        )


# Backward-compatible export alias
ClipboardBridgeStrategy = ClipboardCtrlVStrategy


class TypingStrategyStub:
    """Reserved strategy for simulated character-by-character / HID typing (not implemented in M0)."""

    name = "typing"

    def input_text(
        self,
        ctx: TextInputContext,
        text: str,
        *,
        clear_first: bool = False,
        press_enter: bool = False,
    ) -> TextInputOutcome:
        raise NotImplementedStrategyError(
            "Simulated typing (`method='typing'`) is reserved for a future milestone (HID / IME typing) "
            "and is not enabled in M0. Please retry with `method='gboard_chip'` or `method='clipboard_ctrl_v'`."
        )


class TextInputRegistry:
    def __init__(
        self,
        *,
        gboard_chip_strategy: TextInputStrategy | None = None,
        ctrl_v_strategy: TextInputStrategy | None = None,
    ) -> None:
        gboard = gboard_chip_strategy or GboardChipStrategy()
        ctrl_v = ctrl_v_strategy or ClipboardCtrlVStrategy()
        self._strategies: dict[str, TextInputStrategy] = {
            "gboard_chip": gboard,
            "clipboard_ctrl_v": ctrl_v,
            # Default `clipboard` maps to pure-touch Gboard suggestion bar
            "clipboard": gboard,
            "typing": TypingStrategyStub(),
        }

    def register(self, method: str, strategy: TextInputStrategy) -> None:
        self._strategies[method] = strategy

    def available_methods(self) -> list[str]:
        return sorted(self._strategies.keys())

    def execute(
        self,
        method: str,
        ctx: TextInputContext,
        text: str,
        *,
        clear_first: bool = False,
        press_enter: bool = False,
    ) -> TextInputOutcome:
        strat = self._strategies.get(method)
        if strat is None:
            raise TocoValidationError(
                f"Unknown text input method {method!r}. Available: {self.available_methods()}"
            )
        return strat.input_text(
            ctx,
            text,
            clear_first=clear_first,
            press_enter=press_enter,
        )
