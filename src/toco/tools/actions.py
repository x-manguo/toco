"""High-cohesion device action tools returning unified ResultEnvelope + latest screenshot.

Hard boundaries:
- Zero ADB calls (talks strictly to DeviceDriver HAL under DeviceGate).
- NEVER silently dismisses popups; always returns the latest screenshot for agent judgment.
- Pre-tap pixel-diff blocker is disabled by default (`pre_tap_check=None`).
"""
from __future__ import annotations

from collections import deque
from datetime import datetime
import time
from typing import Any, Callable

from PIL import Image, ImageChops, ImageStat

from toco.core.coords import norm_to_pixel, pixel_to_norm
from toco.core.types import (
    Locator,
    NotImplementedStrategyError,
    ObservationSnapshot,
    ResultEnvelope,
    TocoError,
    TocoValidationError,
)
from toco.devices.base import DeviceDriver, DeviceGate
from toco.models.gateway import DecisionClient
from toco.storage.media import FrameCache, MediaStore
from toco.tools.judge import verify_marked_target
from toco.tools.locate import LocateResult, LocatorRegistry
from toco.tools.recorder import RunRecorder
from toco.tools.stream_touch import (
    AdvanceDirection,
    Direction8,
    MoveAxis,
    VisualMode,
    compute_directional_target_px,
    compute_toward_target_px,
    run_move_until_1d,
    run_move_until_free,
    run_move_until_progress,
    run_move_until_steer,
)
from toco.tools.text_input import TextInputContext, TextInputMethod, TextInputRegistry


def _local_hms() -> str:
    return datetime.now().astimezone().strftime("%H:%M:%S.%f")[:-3]


def _compute_screen_change(before: Image.Image, after: Image.Image) -> dict[str, Any]:
    """Informational visual delta between pre- and post-action screenshots (non-blocking).

    Preserves screen aspect ratio (works across portrait, landscape, UVC, and ADB resolutions)
    and inspects both global delta and local tile peak delta so subtle single-character or small
    widget updates on white backgrounds are reliably detected.
    """
    bw, bh = before.size
    short = max(1, min(bw, bh))
    scale = 144.0 / float(short)
    tw = max(32, int(round(bw * scale)))
    th = max(32, int(round(bh * scale)))

    a = before.convert("RGB").resize((tw, th), Image.Resampling.BILINEAR)
    b = after.convert("RGB").resize((tw, th), Image.Resampling.BILINEAR)
    diff = ImageChops.difference(a, b)
    mean_delta = sum(ImageStat.Stat(diff).mean) / 3.0

    # Per-pixel max channel difference via grayscale/max-channel proxy + exact changed_ratio
    raw_pixels = list(diff.get_flattened_data() if hasattr(diff, "get_flattened_data") else diff.getdata())
    total_px = max(1, tw * th)
    changed_flags = [1 if max(px) > 20 else 0 for px in raw_pixels]
    changed_ratio = sum(changed_flags) / float(total_px)

    # Localized tile peak change (grid ~8 tiles on short edge) catches single-digit/icon updates
    grid_x = 8 if tw <= th else max(8, min(18, int(round(8.0 * tw / max(1, th)))))
    grid_y = 8 if th < tw else max(8, min(18, int(round(8.0 * th / max(1, tw)))))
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


class ActionTools:
    """Self-reliable device manipulation tools wrapped with RunRecorder & DeviceGate."""

    def __init__(
        self,
        *,
        driver: DeviceDriver,
        gate: DeviceGate,
        media: MediaStore,
        recorder: RunRecorder,
        locators: LocatorRegistry,
        text_inputs: TextInputRegistry,
        decision_client: DecisionClient | None = None,
        decision_model: str = "gemini-decision-2",
        pre_tap_check: Any | None = None,
        on_snapshot: Callable[[ObservationSnapshot], None] | None = None,
        on_action_fingerprint: Callable[[str, str, str], dict[str, Any] | None] | None = None,
        budget_check: Callable[[], dict[str, Any] | None] | None = None,
        frame_cache: FrameCache | None = None,
    ):
        self.driver = driver
        self.gate = gate
        self.media = media
        self.recorder = recorder
        self.locators = locators
        self.text_inputs = text_inputs
        self.decision_client = decision_client
        self.decision_model = decision_model
        self.pre_tap_check = pre_tap_check
        self._on_snapshot = on_snapshot
        self._on_action_fingerprint = on_action_fingerprint
        self._budget_check = budget_check
        self.frame_cache = frame_cache
        self._recent_frames: deque[str] = deque(maxlen=16)

    def _invalidate_frame_cache(self) -> None:
        if self.frame_cache is not None:
            self.frame_cache.invalidate()

    def _capture_snapshot(self, *, tag: str = "screen") -> tuple[Image.Image, ObservationSnapshot]:
        img = self.driver.screenshot()
        media_id, path, sha = self.media.save_image(img, tag=tag)
        try:
            fg = self.driver.foreground_app()
        except Exception:
            fg = {"package": None, "activity": None, "display_id": None}
        snap = ObservationSnapshot(
            media_id=media_id,
            image_path=str(path),
            width=img.size[0],
            height=img.size[1],
            foreground_package=fg.get("package"),
            foreground_activity=fg.get("activity"),
            display_id=fg.get("display_id"),
            frame_sha256=sha,
        )
        self._recent_frames.append(media_id)
        if self._on_snapshot is not None:
            self._on_snapshot(snap)
        if self.frame_cache is not None:
            self.frame_cache.put(img, snap)
        return img, snap

    def _get_before_snapshot(
        self,
        *,
        tag: str = "before",
        force_fresh: bool = False,
    ) -> tuple[Image.Image, ObservationSnapshot, bool]:
        """Return `(image, snapshot, reused)` — reusing a fresh `< recent_frame_ttl_ms` frame when available."""
        if not force_fresh and self.frame_cache is not None:
            cached = self.frame_cache.get_if_fresh()
            if cached is not None:
                return cached[0], cached[1], True
        img, snap = self._capture_snapshot(tag=tag)
        return img, snap, False

    def _check_budget_envelope(self, tool_name: str, run_id: str) -> ResultEnvelope | None:
        if self._budget_check is None:
            return None
        violation = self._budget_check()
        if violation is None:
            return None
        return ResultEnvelope(
            ok=False,
            status="blocked",
            run_id=run_id,
            tool=tool_name,
            error_code="budget_exceeded",
            summary=violation["message"],
            data=violation,
        )

    def _resolve_target(
        self,
        before_img: Image.Image,
        locator: Locator,
    ) -> LocateResult:
        return self.locators.locate(
            before_img,
            locator,
            recorder=self.recorder,
            media=self.media,
        )

    def tap(
        self,
        locator: Locator,
        *,
        count: int = 1,
        interval_ms: int = 80,
        wait_after_s: float = 0.45,
        verify_target: bool = False,
        verify_threshold: float = 0.65,
        fresh_capture: bool = False,
    ) -> ResultEnvelope:
        t0 = time.perf_counter()
        eff_count = max(1, min(20, int(count)))
        eff_interval = max(20, min(500, int(interval_ms)))
        with self.recorder.span(
            kind="tool",
            name="tap",
            input_data={
                "locator": locator.model_dump(exclude_none=True),
                "count": eff_count,
                "interval_ms": eff_interval,
                "wait_after_s": wait_after_s,
                "verify_target": verify_target,
            },
        ) as sp:
            blocked = self._check_budget_envelope("tap", sp.run_id)
            if blocked is not None:
                sp.status = "blocked"
                sp.summary = blocked.summary
                sp.output = blocked.model_dump()
                return blocked

            try:
                t_start_hms = _local_hms()
                with self.gate.acquire(reason="tap"):
                    t_bc0 = time.perf_counter()
                    before_img, before_snap, before_reused = self._get_before_snapshot(
                        tag="before_tap", force_fresh=fresh_capture
                    )
                    before_capture_ms = 0.0 if before_reused else round((time.perf_counter() - t_bc0) * 1000.0, 1)

                    t_loc0 = time.perf_counter()
                    loc = self._resolve_target(before_img, locator)
                    locate_ms = round((time.perf_counter() - t_loc0) * 1000.0, 1)

                    if not loc.found or loc.point_px is None:
                        status = "error" if not loc.api_ok else "not_found"
                        err_suffix = f" ({loc.error})" if loc.error else ""
                        env = ResultEnvelope(
                            ok=False,
                            status=status,
                            run_id=sp.run_id,
                            tool="tap",
                            error_code="locate_api_error" if not loc.api_ok else "target_not_found",
                            summary=f"未定位到目标：{locator.resolved_instruction()}{err_suffix}",
                            data={
                                "locator": locator.model_dump(exclude_none=True),
                                "locate": {
                                    "backend": loc.backend,
                                    "confidence": loc.confidence,
                                    "api_calls": loc.api_calls,
                                    "cost_usd": round(loc.cost_usd, 6),
                                    "error": loc.error,
                                    "trace": loc.trace,
                                },
                                "screen_size": [before_snap.width, before_snap.height],
                                "foreground_package": before_snap.foreground_package,
                            },
                            screenshot_id=before_snap.media_id,
                            screenshot_path=before_snap.image_path,
                            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                        )
                        sp.status = status
                        sp.summary = env.summary
                        sp.output = env.data
                        sp.artifacts = {"screenshot_id": before_snap.media_id, **loc.artifacts}
                        return env

                    px, py = loc.point_px[0], loc.point_px[1]
                    verify_info: dict[str, Any] | None = None
                    verify_ms = 0.0
                    if verify_target:
                        if self.decision_client is None:
                            raise TocoValidationError("verify_target=True requires a configured DecisionClient")
                        t_v0 = time.perf_counter()
                        verify_info = verify_marked_target(
                            self.decision_client,
                            before_img,
                            (px, py),
                            locator.resolved_instruction(),
                            media=self.media,
                            recorder=self.recorder,
                            threshold=verify_threshold,
                            model=self.decision_model,
                        )
                        verify_ms = round((time.perf_counter() - t_v0) * 1000.0, 1)
                        if not verify_info["verified"]:
                            mark_id = verify_info.get("marked_media_id") or before_snap.media_id
                            mark_path = verify_info.get("marked_path") or before_snap.image_path
                            env = ResultEnvelope(
                                ok=False,
                                status="not_found",
                                run_id=sp.run_id,
                                tool="tap",
                                error_code="target_verification_failed",
                                summary=(
                                    f"点击前标点复核未通过，已取消点击："
                                    f"norm={loc.point_norm} score={verify_info.get('score')} < {verify_threshold}"
                                ),
                                data={
                                    "point_norm": loc.point_norm,
                                    "point_px": loc.point_px,
                                    "verification": verify_info,
                                    "locate_cost_usd": round(loc.cost_usd, 6),
                                },
                                screenshot_id=mark_id,
                                screenshot_path=mark_path,
                                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                            )
                            sp.status = "not_found"
                            sp.summary = env.summary
                            sp.output = env.data
                            sp.artifacts = {
                                "before_screenshot_id": before_snap.media_id,
                                "screenshot_id": mark_id,
                                **loc.artifacts,
                            }
                            return env

                    if self.pre_tap_check is not None:
                        pre_check = self.pre_tap_check.check(
                            before_image=before_img,
                            latest_image=None,
                            point_px=(px, py),
                            instruction=locator.resolved_instruction(),
                        )
                        if not pre_check.allow_tap:
                            env = ResultEnvelope(
                                ok=False,
                                status="blocked",
                                run_id=sp.run_id,
                                tool="tap",
                                error_code="pre_tap_blocked",
                                summary=f"点击前钩子拦截：{pre_check.reason}",
                                data={"pre_tap_check": pre_check.details, "point_norm": loc.point_norm},
                                screenshot_id=before_snap.media_id,
                                screenshot_path=before_snap.image_path,
                                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                            )
                            sp.status = "blocked"
                            sp.summary = env.summary
                            sp.output = env.data
                            sp.artifacts = {"screenshot_id": before_snap.media_id, **loc.artifacts}
                            return env

                    t_ex0 = time.perf_counter()
                    self._invalidate_frame_cache()
                    if eff_count == 1:
                        self.driver.tap(px, py)
                    elif eff_count == 2:
                        self.driver.double_tap(px, py, interval_ms=eff_interval)
                    else:
                        for i in range(eff_count):
                            self.driver.tap(px, py)
                            if i + 1 < eff_count:
                                time.sleep(eff_interval / 1000.0)
                    driver_exec_ms = round((time.perf_counter() - t_ex0) * 1000.0, 1)

                    t_w0 = time.perf_counter()
                    if wait_after_s > 0:
                        time.sleep(min(float(wait_after_s), 5.0))
                    wait_ms = round((time.perf_counter() - t_w0) * 1000.0, 1)

                    t_ac0 = time.perf_counter()
                    after_img, after_snap = self._capture_snapshot(tag="after_tap")
                    after_capture_ms = round((time.perf_counter() - t_ac0) * 1000.0, 1)
                    t_end_hms = _local_hms()

                delta = _compute_screen_change(before_img, after_img)
                loop_warn = (
                    self._on_action_fingerprint("tap", f"{loc.point_norm}", after_snap.frame_sha256)
                    if self._on_action_fingerprint
                    else None
                )
                data: dict[str, Any] = {
                    "count": eff_count,
                    "point_norm": loc.point_norm,
                    "point_px": loc.point_px,
                    "confidence": loc.confidence,
                    "locator_backend": loc.backend,
                    "locate_cost_usd": round(loc.cost_usd + float((verify_info or {}).get("cost_usd", 0.0)), 6),
                    "verification": verify_info,
                    "screen_size": [after_snap.width, after_snap.height],
                    "foreground_package": after_snap.foreground_package,
                    "foreground_activity": after_snap.foreground_activity,
                    "visual_delta": delta,
                    "before_screenshot_id": before_snap.media_id,
                    "timings_ms": {
                        "started_local": t_start_hms,
                        "ended_local": t_end_hms,
                        "before_reused": before_reused,
                        "before_capture_ms": before_capture_ms,
                        "locate_ms": locate_ms,
                        "verify_ms": verify_ms,
                        "driver_exec_ms": driver_exec_ms,
                        "wait_ms": wait_ms,
                        "after_capture_ms": after_capture_ms,
                    },
                }
                if loop_warn:
                    data["loop_warning"] = loop_warn

                summary = (
                    f"已点击 norm={loc.point_norm} (backend={loc.backend})，"
                    f"画面{'已变化' if delta['screen_changed'] else '未明显变化'}"
                )
                env = ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=sp.run_id,
                    tool="tap",
                    summary=summary,
                    data=data,
                    screenshot_id=after_snap.media_id,
                    screenshot_path=after_snap.image_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "ok"
                sp.summary = summary
                sp.output = data
                sp.artifacts = {
                    "before_screenshot_id": before_snap.media_id,
                    "screenshot_id": after_snap.media_id,
                    **loc.artifacts,
                }
                return env
            except NotImplementedStrategyError as exc:
                return self._error_envelope(sp, "tap", "not_implemented", exc.error_code, str(exc), t0)
            except TocoError as exc:
                return self._error_envelope(sp, "tap", "error", exc.error_code, str(exc), t0)

    def double_tap(
        self,
        locator: Locator,
        *,
        interval_ms: int = 80,
        wait_after_s: float = 0.45,
        fresh_capture: bool = False,
    ) -> ResultEnvelope:
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="double_tap",
            input_data={"locator": locator.model_dump(exclude_none=True), "interval_ms": interval_ms},
        ) as sp:
            blocked = self._check_budget_envelope("double_tap", sp.run_id)
            if blocked is not None:
                sp.status = "blocked"
                sp.summary = blocked.summary
                sp.output = blocked.model_dump()
                return blocked
            try:
                with self.gate.acquire(reason="double_tap"):
                    before_img, before_snap, _ = self._get_before_snapshot(
                        tag="before_dtap", force_fresh=fresh_capture
                    )
                    loc = self._resolve_target(before_img, locator)
                    if not loc.found or loc.point_px is None:
                        status = "error" if not loc.api_ok else "not_found"
                        err_code = "locate_api_error" if not loc.api_ok else "target_not_found"
                        err_suffix = f" ({loc.error})" if loc.error else ""
                        env = ResultEnvelope(
                            ok=False,
                            status=status,
                            run_id=sp.run_id,
                            tool="double_tap",
                            error_code=err_code,
                            summary=f"双击目标未定位到：{locator.resolved_instruction()}{err_suffix}",
                            data={
                                "locator": locator.model_dump(exclude_none=True),
                                "locate": {"backend": loc.backend, "error": loc.error, "trace": loc.trace},
                            },
                            screenshot_id=before_snap.media_id,
                            screenshot_path=before_snap.image_path,
                            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                        )
                        sp.status = status
                        sp.summary = env.summary
                        sp.output = env.data
                        return env

                    px, py = loc.point_px
                    self._invalidate_frame_cache()
                    self.driver.double_tap(px, py, interval_ms=interval_ms)
                    if wait_after_s > 0:
                        time.sleep(min(float(wait_after_s), 5.0))
                    after_img, after_snap = self._capture_snapshot(tag="after_dtap")

                delta = _compute_screen_change(before_img, after_img)
                data = {
                    "point_norm": loc.point_norm,
                    "point_px": loc.point_px,
                    "interval_ms": interval_ms,
                    "locator_backend": loc.backend,
                    "before_screenshot_id": before_snap.media_id,
                    "foreground_package": after_snap.foreground_package,
                    "visual_delta": delta,
                }
                summary = (
                    f"已双击 norm={loc.point_norm} (backend={loc.backend})，"
                    f"画面{'已变化' if delta['screen_changed'] else '未明显变化'}"
                )
                env = ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=sp.run_id,
                    tool="double_tap",
                    summary=summary,
                    data=data,
                    screenshot_id=after_snap.media_id,
                    screenshot_path=after_snap.image_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "ok"
                sp.summary = summary
                sp.output = data
                sp.artifacts = {"screenshot_id": after_snap.media_id, **loc.artifacts}
                return env
            except NotImplementedStrategyError as exc:
                return self._error_envelope(sp, "double_tap", "not_implemented", exc.error_code, str(exc), t0)
            except TocoError as exc:
                return self._error_envelope(sp, "double_tap", "error", exc.error_code, str(exc), t0)

    def long_press(
        self,
        locator: Locator,
        *,
        duration_ms: int = 800,
        wait_after_s: float = 0.45,
        fresh_capture: bool = False,
    ) -> ResultEnvelope:
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="long_press",
            input_data={"locator": locator.model_dump(exclude_none=True), "duration_ms": duration_ms},
        ) as sp:
            blocked = self._check_budget_envelope("long_press", sp.run_id)
            if blocked is not None:
                sp.status = "blocked"
                sp.summary = blocked.summary
                sp.output = blocked.model_dump()
                return blocked
            try:
                with self.gate.acquire(reason="long_press"):
                    before_img, before_snap, _ = self._get_before_snapshot(
                        tag="before_lp", force_fresh=fresh_capture
                    )
                    loc = self._resolve_target(before_img, locator)
                    if not loc.found or loc.point_px is None:
                        status = "error" if not loc.api_ok else "not_found"
                        err_code = "locate_api_error" if not loc.api_ok else "target_not_found"
                        err_suffix = f" ({loc.error})" if loc.error else ""
                        env = ResultEnvelope(
                            ok=False,
                            status=status,
                            run_id=sp.run_id,
                            tool="long_press",
                            error_code=err_code,
                            summary=f"长按目标未定位到：{locator.resolved_instruction()}{err_suffix}",
                            data={
                                "locator": locator.model_dump(exclude_none=True),
                                "locate": {"backend": loc.backend, "error": loc.error, "trace": loc.trace},
                            },
                            screenshot_id=before_snap.media_id,
                            screenshot_path=before_snap.image_path,
                            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                        )
                        sp.status = status
                        sp.summary = env.summary
                        sp.output = env.data
                        return env

                    px, py = loc.point_px
                    self._invalidate_frame_cache()
                    self.driver.long_press(px, py, duration_ms=duration_ms)
                    if wait_after_s > 0:
                        time.sleep(min(float(wait_after_s), 5.0))
                    after_img, after_snap = self._capture_snapshot(tag="after_lp")

                delta = _compute_screen_change(before_img, after_img)
                data = {
                    "point_norm": loc.point_norm,
                    "point_px": loc.point_px,
                    "duration_ms": duration_ms,
                    "locator_backend": loc.backend,
                    "before_screenshot_id": before_snap.media_id,
                    "foreground_package": after_snap.foreground_package,
                    "visual_delta": delta,
                }
                summary = f"已长按 norm={loc.point_norm} ({duration_ms}ms)"
                env = ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=sp.run_id,
                    tool="long_press",
                    summary=summary,
                    data=data,
                    screenshot_id=after_snap.media_id,
                    screenshot_path=after_snap.image_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "ok"
                sp.summary = summary
                sp.output = data
                sp.artifacts = {"screenshot_id": after_snap.media_id, **loc.artifacts}
                return env
            except NotImplementedStrategyError as exc:
                return self._error_envelope(sp, "long_press", "not_implemented", exc.error_code, str(exc), t0)
            except TocoError as exc:
                return self._error_envelope(sp, "long_press", "error", exc.error_code, str(exc), t0)

    def swipe(
        self,
        *,
        start_x: float | None = None,
        start_y: float | None = None,
        end_x: float | None = None,
        end_y: float | None = None,
        direction: str | None = None,
        distance: float = 0.5,
        duration_ms: int = 350,
        wait_after_s: float = 0.45,
        fresh_capture: bool = False,
    ) -> ResultEnvelope:
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="swipe",
            input_data={
                "start": [start_x, start_y],
                "end": [end_x, end_y],
                "direction": direction,
                "distance": distance,
                "duration_ms": duration_ms,
            },
        ) as sp:
            blocked = self._check_budget_envelope("swipe", sp.run_id)
            if blocked is not None:
                sp.status = "blocked"
                sp.summary = blocked.summary
                sp.output = blocked.model_dump()
                return blocked
            try:
                has_explicit_coords = all(
                    v is not None for v in (start_x, start_y, end_x, end_y)
                )
                if has_explicit_coords:
                    sx, sy, ex, ey = (
                        float(start_x),  # type: ignore[arg-type]
                        float(start_y),  # type: ignore[arg-type]
                        float(end_x),  # type: ignore[arg-type]
                        float(end_y),  # type: ignore[arg-type]
                    )
                elif direction is not None:
                    d = direction.strip().lower()
                    dist = max(0.1, min(0.85, float(distance)))
                    half_x = dist * 500.0
                    # Keep vertical `direction` presets inside the scrollable content band [220, 820]
                    # so large distances (e.g. 0.7) don't start on top app bars or bottom nav bars.
                    # Explicit (start_x, start_y, end_x, end_y) calls remain completely unrestricted.
                    center_y = 520.0
                    half_y = min(300.0, dist * 500.0)
                    # Direction describes finger movement (e.g. "up" swipes from bottom to top to scroll down)
                    presets = {
                        "up": (500.0, center_y + half_y, 500.0, center_y - half_y),
                        "down": (500.0, center_y - half_y, 500.0, center_y + half_y),
                        "left": (500.0 + half_x, 500.0, 500.0 - half_x, 500.0),
                        "right": (500.0 - half_x, 500.0, 500.0 + half_x, 500.0),
                    }
                    if d not in presets:
                        raise TocoValidationError(f"Unknown swipe direction: {direction!r} (use up/down/left/right)")
                    sx, sy, ex, ey = presets[d]
                else:
                    raise TocoValidationError(
                        "swipe requires either `direction` or all four normalized coordinates (start_x, start_y, end_x, end_y)"
                    )

                t_start_hms = _local_hms()
                with self.gate.acquire(reason="swipe"):
                    t_bc0 = time.perf_counter()
                    before_img, before_snap, before_reused = self._get_before_snapshot(
                        tag="before_swipe", force_fresh=fresh_capture
                    )
                    before_capture_ms = 0.0 if before_reused else round((time.perf_counter() - t_bc0) * 1000.0, 1)
                    p1 = norm_to_pixel(sx, sy, before_img.size)
                    p2 = norm_to_pixel(ex, ey, before_img.size)
                    t_ex0 = time.perf_counter()
                    self._invalidate_frame_cache()
                    self.driver.swipe(p1[0], p1[1], p2[0], p2[1], duration_ms=duration_ms)
                    driver_exec_ms = round((time.perf_counter() - t_ex0) * 1000.0, 1)
                    t_w0 = time.perf_counter()
                    if wait_after_s > 0:
                        time.sleep(min(float(wait_after_s), 5.0))
                    wait_ms = round((time.perf_counter() - t_w0) * 1000.0, 1)
                    t_ac0 = time.perf_counter()
                    after_img, after_snap = self._capture_snapshot(tag="after_swipe")
                    after_capture_ms = round((time.perf_counter() - t_ac0) * 1000.0, 1)
                    t_end_hms = _local_hms()

                delta = _compute_screen_change(before_img, after_img)
                loop_warn = (
                    self._on_action_fingerprint("swipe", f"{direction or (sx, sy, ex, ey)}", after_snap.frame_sha256)
                    if self._on_action_fingerprint
                    else None
                )
                data: dict[str, Any] = {
                    "start_norm": [round(sx, 1), round(sy, 1)],
                    "end_norm": [round(ex, 1), round(ey, 1)],
                    "start_px": list(p1),
                    "end_px": list(p2),
                    "duration_ms": duration_ms,
                    "visual_delta": delta,
                    "before_screenshot_id": before_snap.media_id,
                    "foreground_package": after_snap.foreground_package,
                    "timings_ms": {
                        "started_local": t_start_hms,
                        "ended_local": t_end_hms,
                        "before_reused": before_reused,
                        "before_capture_ms": before_capture_ms,
                        "driver_exec_ms": driver_exec_ms,
                        "wait_ms": wait_ms,
                        "after_capture_ms": after_capture_ms,
                    },
                }
                if loop_warn:
                    data["loop_warning"] = loop_warn
                summary = (
                    f"已滑动 {data['start_norm']} -> {data['end_norm']}，"
                    f"画面{'已变化' if delta['screen_changed'] else '未明显变化'}"
                )
                env = ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=sp.run_id,
                    tool="swipe",
                    summary=summary,
                    data=data,
                    screenshot_id=after_snap.media_id,
                    screenshot_path=after_snap.image_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "ok"
                sp.summary = summary
                sp.output = data
                sp.artifacts = {"screenshot_id": after_snap.media_id}
                return env
            except TocoError as exc:
                return self._error_envelope(sp, "swipe", "error", exc.error_code, str(exc), t0)

    def type_text(
        self,
        text: str,
        *,
        method: TextInputMethod = "gboard_chip",
        locator: Locator | None = None,
        clear_first: bool = False,
        press_enter: bool = False,
        hide_keyboard: bool = False,
        wait_after_s: float = 0.35,
        fresh_capture: bool = False,
    ) -> ResultEnvelope:
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="type_text",
            input_data={
                "length": len(text),
                "method": method,
                "has_locator": locator is not None,
                "clear_first": clear_first,
                "press_enter": press_enter,
                "hide_keyboard": hide_keyboard,
            },
        ) as sp:
            blocked = self._check_budget_envelope("type_text", sp.run_id)
            if blocked is not None:
                sp.status = "blocked"
                sp.summary = blocked.summary
                sp.output = blocked.model_dump()
                return blocked
            try:
                t_start_hms = _local_hms()
                focus_ms = 0.0
                focus_reused = False
                with self.gate.acquire(reason="type_text"):
                    # Ensure LAN clipboard bridge is awake BEFORE focusing an input field or capturing pre_clip_img
                    if method in ("gboard_chip", "pure_touch_clipboard_chip", "clipboard") and hasattr(self.driver, "ensure_bridge_ready"):
                        try:
                            br = self.driver.ensure_bridge_ready(return_to_previous=True, wait_timeout_s=4.0)
                            if isinstance(br, dict) and br.get("restarted"):
                                self._invalidate_frame_cache()
                        except Exception:
                            pass
                    focus_info: dict[str, Any] | None = None
                    before_type_mid: str | None = None
                    if locator is not None:
                        t_f0 = time.perf_counter()
                        pre_img, pre_snap, focus_reused = self._get_before_snapshot(
                            tag="before_type_focus", force_fresh=fresh_capture
                        )
                        before_type_mid = pre_snap.media_id
                        loc = self._resolve_target(pre_img, locator)
                        if not loc.found or loc.point_px is None:
                            status = "error" if not loc.api_ok else "not_found"
                            err_code = "locate_api_error" if not loc.api_ok else "target_not_found"
                            err_suffix = f" ({loc.error})" if loc.error else ""
                            env = ResultEnvelope(
                                ok=False,
                                status=status,
                                run_id=sp.run_id,
                                tool="type_text",
                                error_code=err_code,
                                summary=f"未定位到输入框：{locator.resolved_instruction()}{err_suffix}",
                                data={
                                    "method": method,
                                    "locate": {"backend": loc.backend, "error": loc.error, "trace": loc.trace},
                                },
                                screenshot_id=pre_snap.media_id,
                                screenshot_path=pre_snap.image_path,
                                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                            )
                            sp.status = status
                            sp.summary = env.summary
                            sp.output = env.data
                            return env
                        self._invalidate_frame_cache()
                        self.driver.tap(loc.point_px[0], loc.point_px[1])
                        time.sleep(0.40)
                        focus_ms = round((time.perf_counter() - t_f0) * 1000.0, 1)
                        focus_info = {"point_norm": loc.point_norm, "point_px": loc.point_px}
                    else:
                        cached_pre = self.frame_cache.get_if_fresh() if self.frame_cache is not None else None
                        if cached_pre is not None:
                            before_type_mid = cached_pre[1].media_id
                        elif self._recent_frames:
                            before_type_mid = self._recent_frames[-1]

                    pre_clip_img: Image.Image | None = None
                    if method in ("gboard_chip", "pure_touch_clipboard_chip", "clipboard"):
                        if locator is not None:
                            # Keyboard just popped after focus tap; capture a fast pre-clipboard frame for Tier-2 diff
                            try:
                                pre_clip_img = self.driver.screenshot()
                            except Exception:
                                pre_clip_img = None
                        else:
                            cached = self.frame_cache.get_if_fresh() if self.frame_cache is not None else None
                            if cached is not None:
                                pre_clip_img = cached[0]
                            else:
                                try:
                                    pre_clip_img = self.driver.screenshot()
                                except Exception:
                                    pre_clip_img = None

                    ctx = TextInputContext(
                        driver=self.driver,
                        locators=self.locators,
                        media=self.media,
                        recorder=self.recorder,
                        decision_client=self.decision_client,
                        decision_model=self.decision_model,
                        pre_clipboard_frame=pre_clip_img,
                    )
                    t_in0 = time.perf_counter()
                    self._invalidate_frame_cache()
                    outcome = self.text_inputs.execute(
                        method,
                        ctx,
                        text,
                        clear_first=clear_first,
                        press_enter=press_enter,
                    )
                    input_exec_ms = round((time.perf_counter() - t_in0) * 1000.0, 1)
                    keyboard_hidden = False
                    keyboard_hide_reason: str | None = None
                    if outcome.ok and hide_keyboard:
                        time.sleep(0.12)
                        ime_vis = self.driver.is_ime_visible()
                        if ime_vis is True:
                            self.driver.press_key("back")
                            keyboard_hidden = True
                            keyboard_hide_reason = "ime_dismissed"
                            time.sleep(0.25)
                        elif ime_vis is False:
                            keyboard_hide_reason = "ime_already_hidden"
                        else:
                            keyboard_hide_reason = "ime_state_unavailable"
                    t_w0 = time.perf_counter()
                    if outcome.ok and wait_after_s > 0:
                        time.sleep(min(float(wait_after_s), 5.0))
                    wait_ms = round((time.perf_counter() - t_w0) * 1000.0, 1)
                    t_ac0 = time.perf_counter()
                    _, after_snap = self._capture_snapshot(tag="after_type")
                    after_capture_ms = round((time.perf_counter() - t_ac0) * 1000.0, 1)
                    t_end_hms = _local_hms()

                data = {
                    **outcome.data,
                    "focus_tap": focus_info,
                    "hide_keyboard_requested": hide_keyboard,
                    "keyboard_hidden": keyboard_hidden,
                    "keyboard_hide_reason": keyboard_hide_reason,
                    "before_screenshot_id": before_type_mid,
                    "foreground_package": after_snap.foreground_package,
                    "timings_ms": {
                        "started_local": t_start_hms,
                        "ended_local": t_end_hms,
                        "focus_reused": focus_reused,
                        "focus_ms": focus_ms,
                        "input_exec_ms": input_exec_ms,
                        "wait_ms": wait_ms,
                        "after_capture_ms": after_capture_ms,
                    },
                }
                summary_text = outcome.summary + ("，已安全收起软键盘" if keyboard_hidden else "")
                env = ResultEnvelope(
                    ok=outcome.ok,
                    status=outcome.status,
                    run_id=sp.run_id,
                    tool="type_text",
                    error_code=outcome.error_code,
                    summary=summary_text,
                    data=data,
                    screenshot_id=after_snap.media_id,
                    screenshot_path=after_snap.image_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = outcome.status
                sp.summary = outcome.summary
                sp.output = data
                sp.artifacts = {"screenshot_id": after_snap.media_id, **outcome.artifacts}
                return env
            except NotImplementedStrategyError as exc:
                return self._error_envelope(sp, "type_text", "not_implemented", exc.error_code, str(exc), t0)
            except TocoError as exc:
                return self._error_envelope(sp, "type_text", "error", exc.error_code, str(exc), t0)

    def press_key(self, key: str, *, wait_after_s: float = 0.35) -> ResultEnvelope:
        t0 = time.perf_counter()
        with self.recorder.span(kind="tool", name="press_key", input_data={"key": key}) as sp:
            blocked = self._check_budget_envelope("press_key", sp.run_id)
            if blocked is not None:
                sp.status = "blocked"
                sp.summary = blocked.summary
                sp.output = blocked.model_dump()
                return blocked
            try:
                with self.gate.acquire(reason=f"press_key:{key}"):
                    before_key_mid: str | None = None
                    cached_key = self.frame_cache.get_if_fresh() if self.frame_cache is not None else None
                    if cached_key is not None:
                        before_key_mid = cached_key[1].media_id
                    elif self._recent_frames:
                        before_key_mid = self._recent_frames[-1]
                    self._invalidate_frame_cache()
                    self.driver.press_key(key)
                    if wait_after_s > 0:
                        time.sleep(min(float(wait_after_s), 5.0))
                    _, after_snap = self._capture_snapshot(tag="after_key")

                data = {
                    "key": key,
                    "before_screenshot_id": before_key_mid,
                    "foreground_package": after_snap.foreground_package,
                    "foreground_activity": after_snap.foreground_activity,
                }
                summary = f"已按键 {key}"
                env = ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=sp.run_id,
                    tool="press_key",
                    summary=summary,
                    data=data,
                    screenshot_id=after_snap.media_id,
                    screenshot_path=after_snap.image_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "ok"
                sp.summary = summary
                sp.output = data
                sp.artifacts = {"screenshot_id": after_snap.media_id}
                return env
            except NotImplementedStrategyError as exc:
                return self._error_envelope(sp, "press_key", "not_implemented", exc.error_code, str(exc), t0)
            except TocoError as exc:
                return self._error_envelope(sp, "press_key", "error", exc.error_code, str(exc), t0)

    def wait(self, seconds: float = 1.0) -> ResultEnvelope:
        t0 = time.perf_counter()
        sec = max(0.05, min(15.0, float(seconds)))
        with self.recorder.span(kind="tool", name="wait", input_data={"seconds": sec}) as sp:
            try:
                time.sleep(sec)
                with self.gate.acquire(reason="wait_observe"):
                    _, snap = self._capture_snapshot(tag="after_wait")
                summary = f"等待 {sec:.2f}s 并刷新截图"
                env = ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=sp.run_id,
                    tool="wait",
                    summary=summary,
                    data={"waited_seconds": sec, "foreground_package": snap.foreground_package},
                    screenshot_id=snap.media_id,
                    screenshot_path=snap.image_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "ok"
                sp.summary = summary
                sp.output = env.data
                sp.artifacts = {"screenshot_id": snap.media_id}
                return env
            except TocoError as exc:
                return self._error_envelope(sp, "wait", "error", exc.error_code, str(exc), t0)

    # --- M1 Streaming Touch Tools (`touch_down`, `touch_move`, `move_until`, `touch_up`) ---

    def touch_down(
        self,
        locator: Locator,
        *,
        hold_wait_s: float = 0.55,
        ttl_ms: int = 60000,
    ) -> ResultEnvelope:
        """Press and HOLD finger on target (without releasing), then return live screenshot."""
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="touch_down",
            input_data={
                "locator": locator.model_dump(exclude_none=True),
                "hold_wait_s": hold_wait_s,
                "ttl_ms": ttl_ms,
            },
        ) as sp:
            blocked = self._check_budget_envelope("touch_down", sp.run_id)
            if blocked is not None:
                sp.status = "blocked"
                sp.summary = blocked.summary
                sp.output = blocked.model_dump()
                return blocked
            try:
                with self.gate.acquire(reason="touch_down"):
                    before_img, before_snap, _ = self._get_before_snapshot(tag="before_td")
                    loc = self._resolve_target(before_img, locator)
                    if not loc.found or loc.point_px is None:
                        status = "error" if not loc.api_ok else "not_found"
                        err_code = "locate_api_error" if not loc.api_ok else "target_not_found"
                        err_suffix = f" ({loc.error})" if loc.error else ""
                        env = ResultEnvelope(
                            ok=False,
                            status=status,  # type: ignore[arg-type]
                            run_id=sp.run_id,
                            tool="touch_down",
                            error_code=err_code,
                            summary=f"未定位到按压目标：{locator.resolved_instruction()}{err_suffix}",
                            data={
                                "locator": locator.model_dump(exclude_none=True),
                                "locate": {"backend": loc.backend, "error": loc.error, "trace": loc.trace},
                            },
                            screenshot_id=before_snap.media_id,
                            screenshot_path=before_snap.image_path,
                            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                        )
                        sp.status = status
                        sp.summary = env.summary
                        sp.output = env.data
                        return env

                    px, py = loc.point_px
                    self._invalidate_frame_cache()
                    touch_id = self.driver.touch_down(px, py, ttl_ms=ttl_ms)
                    if hold_wait_s > 0:
                        time.sleep(min(float(hold_wait_s), 4.0))
                    _, after_snap = self._capture_snapshot(tag="after_td")

                data = {
                    "touch_id": touch_id,
                    "finger_held": True,
                    "ttl_ms": ttl_ms,
                    "point_norm": loc.point_norm,
                    "point_px": loc.point_px,
                    "locator_backend": loc.backend,
                    "locate_cost_usd": round(loc.cost_usd, 6),
                    "before_screenshot_id": before_snap.media_id,
                    "foreground_package": after_snap.foreground_package,
                }
                summary = f"已按住不放 touch_id={touch_id} norm={loc.point_norm} (TTL={ttl_ms}ms)"
                env = ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=sp.run_id,
                    tool="touch_down",
                    summary=summary,
                    data=data,
                    screenshot_id=after_snap.media_id,
                    screenshot_path=after_snap.image_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "ok"
                sp.summary = summary
                sp.output = data
                sp.artifacts = {"screenshot_id": after_snap.media_id, **loc.artifacts}
                return env
            except NotImplementedStrategyError as exc:
                return self._error_envelope(sp, "touch_down", "not_implemented", exc.error_code, str(exc), t0)
            except TocoError as exc:
                return self._error_envelope(sp, "touch_down", "error", exc.error_code, str(exc), t0)

    def touch_move(
        self,
        touch_id: str,
        *,
        locator: Locator | None = None,
        waypoints: list[list[float]] | None = None,
        direction: Direction8 | None = None,
        toward: Locator | list[float] | None = None,
        distance_norm: float | None = None,
        distance_px: float | None = None,
        dx_norm: float | None = None,
        dy_norm: float | None = None,
        steps: int = 3,
        wait_after_s: float = 0.25,
    ) -> ResultEnvelope:
        """Slide an already-held finger via 1 of 4 addressing modes:
        1) `locator`: directly to a located UI element
        2) `waypoints`: along multi-turn [[x_norm, y_norm], ...] (optionally ending at `locator`)
        3) `direction` (8 compass directions) + `distance_px` / `distance_norm`
        4) `toward` (Locator or [x_norm, y_norm]) + `distance_px` / `distance_norm` (advance bounded step toward target)
        Or raw `(dx_norm, dy_norm)` delta.
        """
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="touch_move",
            input_data={
                "touch_id": touch_id,
                "locator": locator.model_dump(exclude_none=True) if locator else None,
                "waypoints": waypoints,
                "direction": direction,
                "toward": toward.model_dump(exclude_none=True) if isinstance(toward, Locator) else toward,
                "distance_norm": distance_norm,
                "distance_px": distance_px,
                "dx_norm": dx_norm,
                "dy_norm": dy_norm,
                "steps": steps,
            },
        ) as sp:
            blocked = self._check_budget_envelope("touch_move", sp.run_id)
            if blocked is not None:
                sp.status = "blocked"
                sp.summary = blocked.summary
                sp.output = blocked.model_dump()
                return blocked
            try:
                if (
                    locator is None
                    and not waypoints
                    and direction is None
                    and toward is None
                    and dx_norm is None
                    and dy_norm is None
                ):
                    raise TocoValidationError(
                        "touch_move requires `locator`, `waypoints`, `direction`, `toward`, or (`dx_norm` / `dy_norm`)"
                    )

                with self.gate.acquire(reason="touch_move"):
                    before_img, before_snap, _ = self._get_before_snapshot(tag="before_tm")
                    extra_artifacts: dict[str, str] = {}
                    locate_cost = 0.0
                    path_norm: list[list[float]] = []

                    if waypoints:
                        pts_px: list[tuple[int, int]] = []
                        for wp in waypoints:
                            if len(wp) != 2:
                                raise TocoValidationError(f"Each waypoint must be [x_norm, y_norm], got {wp!r}")
                            px_pt = norm_to_pixel(float(wp[0]), float(wp[1]), before_img.size)
                            pts_px.append(px_pt)
                            path_norm.append([round(float(wp[0]), 1), round(float(wp[1]), 1)])
                        # Optionally append a final visually-located target right at the end of the waypoint path!
                        if locator is not None:
                            loc = self._resolve_target(before_img, locator)
                            locate_cost = loc.cost_usd
                            extra_artifacts.update(loc.artifacts)
                            if not loc.found or loc.point_px is None:
                                status = "error" if not loc.api_ok else "not_found"
                                err_code = "locate_api_error" if not loc.api_ok else "target_not_found"
                                env = ResultEnvelope(
                                    ok=False,
                                    status=status,  # type: ignore[arg-type]
                                    run_id=sp.run_id,
                                    tool="touch_move",
                                    error_code=err_code,
                                    summary=f"路径终点目标未定位到：{locator.resolved_instruction()}（手指仍保持按压）",
                                    data={"touch_id": touch_id, "finger_held": True},
                                    screenshot_id=before_snap.media_id,
                                    screenshot_path=before_snap.image_path,
                                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                                )
                                sp.status = status
                                sp.summary = env.summary
                                sp.output = env.data
                                return env
                            pts_px.append((loc.point_px[0], loc.point_px[1]))
                            path_norm.append([loc.point_norm[0], loc.point_norm[1]])
                        self._invalidate_frame_cache()
                        self.driver.touch_move_path(touch_id, pts_px, steps_per_segment=max(2, steps))
                        tx_px, ty_px = pts_px[-1]
                        tx_norm, ty_norm = path_norm[-1]
                    elif direction is not None:
                        active = self.driver.active_touch()
                        if active is None or active.get("touch_id") != touch_id:
                            raise TocoValidationError(f"No active touch stream matching {touch_id!r}")
                        tx_px, ty_px = compute_directional_target_px(
                            int(active["x_px"]),
                            int(active["y_px"]),
                            before_img.size,
                            direction=direction,
                            distance_px=distance_px,
                            distance_norm=distance_norm,
                        )
                        tx_norm, ty_norm = pixel_to_norm(tx_px, ty_px, before_img.size)
                        self._invalidate_frame_cache()
                        self.driver.touch_move(touch_id, tx_px, ty_px, steps=max(3, steps))
                    elif toward is not None:
                        active = self.driver.active_touch()
                        if active is None or active.get("touch_id") != touch_id:
                            raise TocoValidationError(f"No active touch stream matching {touch_id!r}")
                        if isinstance(toward, Locator):
                            loc = self._resolve_target(before_img, toward)
                            locate_cost = loc.cost_usd
                            extra_artifacts.update(loc.artifacts)
                            if not loc.found or loc.point_px is None:
                                status = "error" if not loc.api_ok else "not_found"
                                err_code = "locate_api_error" if not loc.api_ok else "target_not_found"
                                env = ResultEnvelope(
                                    ok=False,
                                    status=status,  # type: ignore[arg-type]
                                    run_id=sp.run_id,
                                    tool="touch_move",
                                    error_code=err_code,
                                    summary=f"推进参考目标未定位到：{toward.resolved_instruction()}（手指仍保持按压）",
                                    data={"touch_id": touch_id, "finger_held": True},
                                    screenshot_id=before_snap.media_id,
                                    screenshot_path=before_snap.image_path,
                                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                                )
                                sp.status = status
                                sp.summary = env.summary
                                sp.output = env.data
                                return env
                            goal_px = (int(loc.point_px[0]), int(loc.point_px[1]))
                        else:
                            if len(toward) != 2:
                                raise TocoValidationError(f"`toward` coordinate must be [x_norm, y_norm], got {toward!r}")
                            goal_px = norm_to_pixel(float(toward[0]), float(toward[1]), before_img.size)
                        tx_px, ty_px = compute_toward_target_px(
                            int(active["x_px"]),
                            int(active["y_px"]),
                            goal_px[0],
                            goal_px[1],
                            before_img.size,
                            distance_px=distance_px,
                            distance_norm=distance_norm,
                        )
                        tx_norm, ty_norm = pixel_to_norm(tx_px, ty_px, before_img.size)
                        self._invalidate_frame_cache()
                        self.driver.touch_move(touch_id, tx_px, ty_px, steps=max(3, steps))
                    elif locator is not None:
                        loc = self._resolve_target(before_img, locator)
                        locate_cost = loc.cost_usd
                        extra_artifacts.update(loc.artifacts)
                        if not loc.found or loc.point_px is None:
                            status = "error" if not loc.api_ok else "not_found"
                            err_code = "locate_api_error" if not loc.api_ok else "target_not_found"
                            env = ResultEnvelope(
                                ok=False,
                                status=status,  # type: ignore[arg-type]
                                run_id=sp.run_id,
                                tool="touch_move",
                                error_code=err_code,
                                summary=f"滑向目标未定位到：{locator.resolved_instruction()}（手指仍保持按压）",
                                data={"touch_id": touch_id, "finger_held": True},
                                screenshot_id=before_snap.media_id,
                                screenshot_path=before_snap.image_path,
                                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                            )
                            sp.status = status
                            sp.summary = env.summary
                            sp.output = env.data
                            return env
                        tx_px, ty_px = loc.point_px
                        tx_norm, ty_norm = loc.point_norm[0], loc.point_norm[1]
                        self._invalidate_frame_cache()
                        self.driver.touch_move(touch_id, tx_px, ty_px, steps=steps)
                    else:
                        active = self.driver.active_touch()
                        if active is None or active.get("touch_id") != touch_id:
                            raise TocoValidationError(f"No active touch stream matching {touch_id!r}")
                        cur_nx, cur_ny = pixel_to_norm(active["x_px"], active["y_px"], before_img.size)
                        tx_norm = max(0.0, min(1000.0, cur_nx + float(dx_norm or 0.0)))
                        ty_norm = max(0.0, min(1000.0, cur_ny + float(dy_norm or 0.0)))
                        tx_px, ty_px = norm_to_pixel(tx_norm, ty_norm, before_img.size)
                        self._invalidate_frame_cache()
                        self.driver.touch_move(touch_id, tx_px, ty_px, steps=steps)

                    if wait_after_s > 0:
                        time.sleep(min(float(wait_after_s), 3.0))
                    _, after_snap = self._capture_snapshot(tag="after_tm")

                data = {
                    "touch_id": touch_id,
                    "finger_held": True,
                    "point_norm": [round(tx_norm, 1), round(ty_norm, 1)],
                    "point_px": [tx_px, ty_px],
                    "waypoints_executed": path_norm if path_norm else None,
                    "locate_cost_usd": round(locate_cost, 6),
                    "before_screenshot_id": before_snap.media_id,
                    "foreground_package": after_snap.foreground_package,
                }
                summary = (
                    f"已沿 {len(path_norm)} 个拐点平滑滑至 norm={data['point_norm']}（保持按压）"
                    if path_norm
                    else f"已滑动按住的手指至 norm={data['point_norm']}（保持按压）"
                )
                env = ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=sp.run_id,
                    tool="touch_move",
                    summary=summary,
                    data=data,
                    screenshot_id=after_snap.media_id,
                    screenshot_path=after_snap.image_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "ok"
                sp.summary = summary
                sp.output = data
                sp.artifacts = {"screenshot_id": after_snap.media_id, **extra_artifacts}
                return env
            except NotImplementedStrategyError as exc:
                return self._error_envelope(sp, "touch_move", "not_implemented", exc.error_code, str(exc), t0)
            except TocoError as exc:
                return self._error_envelope(sp, "touch_move", "error", exc.error_code, str(exc), t0)

    def move_until(
        self,
        touch_id: str,
        goal: str,
        *,
        axis: MoveAxis = "horizontal",
        advance_direction: AdvanceDirection | None = None,
        under_condition: str | None = None,
        aligned_condition: str | None = None,
        over_condition: str | None = None,
        visual_mode: VisualMode | None = None,
        neg_label: str | None = None,
        pos_label: str | None = None,
        target_locator: Locator | None = None,
        steer_hint: str | None = None,
        step_sizes_norm: dict[str, float] | None = None,
        step_sizes_px: dict[str, int] | None = None,
        watch_box_norm: list[float] | None = None,
        step_norm: float = 140.0,
        slight_step_norm: float = 42.0,
        min_step_norm: float = 10.0,
        bracket_tol_norm: float = 14.0,
        probe_step_norm: float = 75.0,
        max_iters: int = 10,
        release: bool = False,
        wait_after_move_s: float = 0.25,
    ) -> ResultEnvelope:
        """Closed-loop visual streaming move powered by the Decision model.

        Set `release=False` (default) to pause at the converged position while keeping the finger
        held down so the upper planner can visually confirm before calling `touch_up`.
        Set `release=True` to automatically lift the finger once the Decision model confirms convergence.
        """
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="move_until",
            input_data={
                "touch_id": touch_id,
                "goal": goal,
                "axis": axis,
                "step_norm": step_norm,
                "max_iters": max_iters,
                "release": release,
            },
        ) as sp:
            blocked = self._check_budget_envelope("move_until", sp.run_id)
            if blocked is not None:
                sp.status = "blocked"
                sp.summary = blocked.summary
                sp.output = blocked.model_dump()
                return blocked
            try:
                if self.decision_client is None:
                    raise TocoValidationError("move_until requires a configured DecisionClient")

                with self.gate.acquire(reason="move_until"):
                    before_mu_mid: str | None = None
                    cached_mu = self.frame_cache.get_if_fresh() if self.frame_cache is not None else None
                    if cached_mu is not None:
                        before_mu_mid = cached_mu[1].media_id
                    elif self._recent_frames:
                        before_mu_mid = self._recent_frames[-1]
                    self._invalidate_frame_cache()
                    active = self.driver.active_touch()
                    if active is None or active.get("touch_id") != touch_id:
                        raise TocoValidationError(f"No active touch stream matching {touch_id!r}")

                    if axis == "steer":
                        res = run_move_until_steer(
                            driver=self.driver,
                            locators=self.locators,
                            client=self.decision_client,
                            media=self.media,
                            recorder=self.recorder,
                            touch_id=touch_id,
                            goal=goal,
                            steer_hint=steer_hint,
                            aligned_condition=aligned_condition,
                            target_locator=target_locator,
                            step_sizes_norm=step_sizes_norm,
                            step_sizes_px=step_sizes_px,
                            watch_box_norm=watch_box_norm,
                            max_iters=max_iters,
                            wait_after_move_s=wait_after_move_s,
                            model=self.decision_model,
                        )
                    elif axis == "free":
                        res = run_move_until_free(
                            driver=self.driver,
                            locators=self.locators,
                            client=self.decision_client,
                            media=self.media,
                            recorder=self.recorder,
                            touch_id=touch_id,
                            goal=goal,
                            target_locator=target_locator,
                            aligned_condition=aligned_condition,
                            watch_box_norm=watch_box_norm,
                            max_iters=max_iters,
                            wait_after_move_s=wait_after_move_s,
                            model=self.decision_model,
                        )
                    elif (
                        advance_direction is not None
                        or visual_mode is not None
                        or under_condition is not None
                        or over_condition is not None
                        or aligned_condition is not None
                    ):
                        res = run_move_until_progress(
                            driver=self.driver,
                            client=self.decision_client,
                            media=self.media,
                            recorder=self.recorder,
                            touch_id=touch_id,
                            goal=goal,
                            axis=axis,
                            advance_direction=advance_direction or "auto",
                            visual_mode=visual_mode,
                            under_condition=under_condition,
                            aligned_condition=aligned_condition,
                            over_condition=over_condition,
                            neg_label=neg_label,
                            pos_label=pos_label,
                            watch_box_norm=watch_box_norm,
                            step_norm=step_norm,
                            slight_step_norm=slight_step_norm,
                            min_step_norm=min_step_norm,
                            bracket_tol_norm=bracket_tol_norm,
                            probe_step_norm=probe_step_norm,
                            max_iters=max_iters,
                            wait_after_move_s=wait_after_move_s,
                            model=self.decision_model,
                        )
                    else:
                        res = run_move_until_1d(
                            driver=self.driver,
                            client=self.decision_client,
                            media=self.media,
                            recorder=self.recorder,
                            touch_id=touch_id,
                            goal=goal,
                            axis=axis,
                            watch_box_norm=watch_box_norm,
                            step_norm=step_norm,
                            slight_step_norm=slight_step_norm,
                            min_step_norm=min_step_norm,
                            bracket_tol_norm=bracket_tol_norm,
                            max_iters=max_iters,
                            wait_after_move_s=wait_after_move_s,
                            model=self.decision_model,
                        )

                    release_info: dict[str, Any] | None = None
                    final_id = res["last_media_id"]
                    final_path = res["last_path"]
                    finger_held = True
                    if release and res["converged"]:
                        release_info = self.driver.touch_up(touch_id)
                        finger_held = False
                        time.sleep(0.35)
                        _, after_snap = self._capture_snapshot(tag="after_mu_release")
                        final_id = after_snap.media_id
                        final_path = after_snap.image_path

                data = {
                    **res,
                    "touch_id": touch_id,
                    "before_screenshot_id": before_mu_mid,
                    "release_requested": release,
                    "released": release_info is not None,
                    "release_info": release_info,
                    "finger_held": finger_held,
                }
                status = "ok" if res["converged"] else "not_found"
                summary = (
                    f"move_until({axis}) 经 {res['iterations']} 轮闭环已收敛"
                    f"（{'已自动抬起' if not finger_held else '手指保持按压，等待上层确认后 touch_up'}）"
                    if res["converged"]
                    else f"move_until({axis}) 达最大迭代 {res['iterations']} 轮尚未完全收敛（手指仍保持按压）"
                )
                env = ResultEnvelope(
                    ok=bool(res["converged"]),
                    status=status,  # type: ignore[arg-type]
                    run_id=sp.run_id,
                    tool="move_until",
                    error_code=None if res["converged"] else "move_until_not_converged",
                    summary=summary,
                    data=data,
                    screenshot_id=final_id,
                    screenshot_path=final_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = status
                sp.summary = summary
                sp.output = data
                if final_id:
                    sp.artifacts = {"screenshot_id": final_id}
                return env
            except NotImplementedStrategyError as exc:
                return self._error_envelope(sp, "move_until", "not_implemented", exc.error_code, str(exc), t0)
            except TocoError as exc:
                return self._error_envelope(sp, "move_until", "error", exc.error_code, str(exc), t0)

    def touch_up(
        self,
        touch_id: str | None = None,
        *,
        cancel: bool = False,
        wait_after_s: float = 0.40,
    ) -> ResultEnvelope:
        """Release (or cancel) the currently held finger and capture final screenshot."""
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="touch_up",
            input_data={"touch_id": touch_id, "cancel": cancel},
        ) as sp:
            try:
                with self.gate.acquire(reason="touch_up"):
                    before_tu_mid: str | None = None
                    cached_tu = self.frame_cache.get_if_fresh() if self.frame_cache is not None else None
                    if cached_tu is not None:
                        before_tu_mid = cached_tu[1].media_id
                    elif self._recent_frames:
                        before_tu_mid = self._recent_frames[-1]
                    self._invalidate_frame_cache()
                    info = self.driver.touch_up(touch_id, cancel=cancel)
                    if wait_after_s > 0:
                        time.sleep(min(float(wait_after_s), 3.0))
                    _, after_snap = self._capture_snapshot(tag="after_tu")

                data = {
                    **info,
                    "finger_held": False,
                    "before_screenshot_id": before_tu_mid,
                    "foreground_package": after_snap.foreground_package,
                }
                summary = (
                    f"已{'取消' if cancel else '抬起'}手指 touch_id={info.get('touch_id', touch_id)} "
                    f"(moves={info.get('move_count', 0)}, held={info.get('held_ms', 0.0)}ms)"
                )
                env = ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=sp.run_id,
                    tool="touch_up",
                    summary=summary,
                    data=data,
                    screenshot_id=after_snap.media_id,
                    screenshot_path=after_snap.image_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "ok"
                sp.summary = summary
                sp.output = data
                sp.artifacts = {"screenshot_id": after_snap.media_id}
                return env
            except NotImplementedStrategyError as exc:
                return self._error_envelope(sp, "touch_up", "not_implemented", exc.error_code, str(exc), t0)
            except TocoError as exc:
                return self._error_envelope(sp, "touch_up", "error", exc.error_code, str(exc), t0)

    def need_human(
        self,
        reason: str,
        instruction: str,
        *,
        category: str = "general",
    ) -> ResultEnvelope:
        """Pause cleanly and hand over control to a human operator (password/OTP/CAPTCHA/payment)."""
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="need_human",
            input_data={"reason": reason, "instruction": instruction, "category": category},
        ) as sp:
            snap: ObservationSnapshot | None = None
            try:
                with self.gate.acquire(reason="need_human_snapshot"):
                    _, snap = self._capture_snapshot(tag="need_human")
            except Exception:
                snap = None

            state = self.recorder.store.get_task_state(self.recorder.session_id)
            state.status = "waiting_human"
            state.notes.append(f"[need_human:{category}] {reason} -> {instruction}")
            self.recorder.store.save_task_state(state)

            data = {
                "category": category,
                "reason": reason,
                "instruction": instruction,
                "resume_hint": "人工完成后调用 observe() 同步最新画面即可继续执行。",
            }
            summary = f"需要人工接管（{category}）：{reason}"
            env = ResultEnvelope(
                ok=True,
                status="need_human",
                run_id=sp.run_id,
                tool="need_human",
                summary=summary,
                data=data,
                screenshot_id=snap.media_id if snap else None,
                screenshot_path=snap.image_path if snap else None,
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
            sp.status = "need_human"
            sp.summary = summary
            sp.output = data
            if snap:
                sp.artifacts = {"screenshot_id": snap.media_id}
            return env

    def _error_envelope(
        self,
        sp: Any,
        tool: str,
        status: str,
        error_code: str,
        message: str,
        t0: float,
    ) -> ResultEnvelope:
        env = ResultEnvelope(
            ok=False,
            status=status,  # type: ignore[arg-type]
            run_id=sp.run_id,
            tool=tool,
            error_code=error_code,
            summary=message,
            data={"error": message},
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
        sp.status = status
        sp.summary = message
        sp.output = env.data
        return env
