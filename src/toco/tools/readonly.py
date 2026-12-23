"""Read-only observation, zoom, dry-run localization, folder-tree forensic inspection, and roadbooks."""
from __future__ import annotations

from pathlib import Path
import time
from typing import Any, Callable, Literal

from PIL import Image

from toco.core.coords import norm_box_to_pixel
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
from toco.storage.db import RunStore
from toco.storage.media import FrameCache, MediaStore, build_keyframe_collage
from toco.tools.judge import ask_decision, verify_marked_target
from toco.tools.locate import LocatorRegistry
from toco.tools.python_sandbox import DEFAULT_TIMEOUT_S, execute_python_sandbox
from toco.tools.recorder import RunRecorder


class ReadonlyTools:
    """Zero-side-effect perception, forensic drill-down, collage, roadbook, and scratchpad tools."""

    def __init__(
        self,
        *,
        driver: DeviceDriver,
        gate: DeviceGate,
        store: RunStore,
        media: MediaStore,
        recorder: RunRecorder,
        locators: LocatorRegistry,
        knowledge_base_dir: Path,
        get_last_snapshot: Callable[[], ObservationSnapshot | None],
        on_snapshot: Callable[[ObservationSnapshot], None],
        decision_client: DecisionClient | None = None,
        decision_model: str = "gemini-decision-1",
        frame_cache: FrameCache | None = None,
    ):
        self.driver = driver
        self.gate = gate
        self.store = store
        self.media = media
        self.recorder = recorder
        self.locators = locators
        self.knowledge_base_dir = Path(knowledge_base_dir)
        self._get_last_snapshot = get_last_snapshot
        self._on_snapshot = on_snapshot
        self.decision_client = decision_client
        self.decision_model = decision_model
        self.frame_cache = frame_cache

    def observe(self) -> ResultEnvelope:
        t0 = time.perf_counter()
        with self.recorder.span(kind="tool", name="observe", input_data={}) as sp:
            try:
                with self.gate.acquire(reason="observe"):
                    img = self.driver.screenshot()
                    media_id, path, sha = self.media.save_image(img, tag="observe")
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
                self._on_snapshot(snap)
                if self.frame_cache is not None:
                    self.frame_cache.put(img, snap)

                # If session was waiting for human, observing re-syncs back to active
                state = self.store.get_task_state(self.recorder.session_id)
                if state.status == "waiting_human":
                    state.status = "active"
                    self.store.save_task_state(state)

                orientation = "landscape" if snap.width > snap.height else "portrait"
                obs_data = {
                    **snap.model_dump(),
                    "orientation": orientation,
                    "coord_space": "0..1000",
                }
                summary = (
                    f"屏幕方向 {orientation}（坐标系 [0..1000]），前台 {snap.foreground_package or 'unknown'}"
                )
                env = ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=sp.run_id,
                    tool="observe",
                    summary=summary,
                    data=obs_data,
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
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=sp.run_id,
                    tool="observe",
                    error_code=exc.error_code,
                    summary=str(exc),
                    data={"error": str(exc)},
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "error"
                sp.summary = env.summary
                sp.output = env.data
                return env

    def crop_zoom(
        self,
        box_norm: list[float],
        *,
        media_id: str | None = None,
        upscale_to: int = 800,
    ) -> ResultEnvelope:
        """Crop a normalized [x0, y0, x1, y1] region from an existing frame (or fresh observe) for close inspection."""
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="crop_zoom",
            input_data={"box_norm": box_norm, "media_id": media_id, "upscale_to": upscale_to},
        ) as sp:
            try:
                source_id = media_id
                if source_id is None:
                    last = self._get_last_snapshot()
                    if last is not None:
                        source_id = last.media_id
                    else:
                        obs = self.observe()
                        if not obs.ok or not obs.screenshot_id:
                            return obs
                        source_id = obs.screenshot_id

                img = self.media.load_image(source_id)
                box_px = norm_box_to_pixel(box_norm, img.size)
                crop = img.crop(tuple(box_px))
                # Record exact actual cropped normalized bounds (zero pixel-rounding drift, supports chained zooms)
                iw, ih = max(1, img.size[0]), max(1, img.size[1])
                actual_box_norm = [
                    (box_px[0] / float(iw)) * 1000.0,
                    (box_px[1] / float(ih)) * 1000.0,
                    (box_px[2] / float(iw)) * 1000.0,
                    (box_px[3] / float(ih)) * 1000.0,
                ]
                if upscale_to and max(crop.size) < upscale_to:
                    scale = upscale_to / float(max(crop.size))
                    crop = crop.resize(
                        (max(1, round(crop.size[0] * scale)), max(1, round(crop.size[1] * scale))),
                        Image.Resampling.LANCZOS,
                    )
                crop_id, crop_path, _ = self.media.save_image(crop, tag="crop_zoom")
                crop_meta = self.media.register_crop(
                    crop_id,
                    source_media_id=source_id,
                    box_norm=actual_box_norm,
                    source_size=img.size,
                )
                data = {
                    "source_media_id": source_id,
                    "coord_frame_id": crop_id,
                    "box_norm": box_norm,
                    "full_box_norm": [round(float(v), 2) for v in crop_meta["full_box_norm"]],
                    "zoom_depth": crop_meta["depth"],
                    "box_px": box_px,
                    "crop_size": list(crop.size),
                }
                summary = (
                    f"已局部放大 {box_norm} -> {crop_id} "
                    f"（可直接在 tap/long_press/type_text 中传 coord_frame='{crop_id}' 并报该放大图内 [0..1000] 局部坐标）"
                )
                env = ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=sp.run_id,
                    tool="crop_zoom",
                    summary=summary,
                    data=data,
                    screenshot_id=crop_id,
                    screenshot_path=str(crop_path),
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "ok"
                sp.summary = summary
                sp.output = data
                sp.artifacts = {"source_media_id": source_id, "screenshot_id": crop_id}
                return env
            except TocoError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=sp.run_id,
                    tool="crop_zoom",
                    error_code=exc.error_code,
                    summary=str(exc),
                    data={"error": str(exc)},
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "error"
                sp.summary = env.summary
                sp.output = env.data
                return env

    def locate(
        self,
        locator: Locator,
        *,
        media_id: str | None = None,
        verify_target: bool = False,
        verify_threshold: float = 0.65,
    ) -> ResultEnvelope:
        """Locate a control WITHOUT tapping; returns coordinates + crosshair preview (optional visual mark audit)."""
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="locate",
            input_data={
                "locator": locator.model_dump(exclude_none=True),
                "media_id": media_id,
                "verify_target": verify_target,
            },
        ) as sp:
            try:
                source_id = media_id
                if source_id is None:
                    with self.gate.acquire(reason="locate_capture"):
                        img = self.driver.screenshot()
                    source_id, _, _ = self.media.save_image(img, tag="locate_src")
                else:
                    img = self.media.load_image(source_id)

                loc = self.locators.locate(img, locator, recorder=self.recorder, media=self.media)
                verify_info: dict[str, Any] | None = None
                verified_ok = True
                if loc.found and loc.point_px is not None and verify_target:
                    if self.decision_client is None:
                        raise TocoValidationError("verify_target=True requires a configured DecisionClient")
                    verify_info = verify_marked_target(
                        self.decision_client,
                        img,
                        (loc.point_px[0], loc.point_px[1]),
                        locator.resolved_instruction(),
                        media=self.media,
                        recorder=self.recorder,
                        threshold=verify_threshold,
                        model=self.decision_model,
                    )
                    verified_ok = bool(verify_info["verified"])

                effective_ok = bool(loc.found and verified_ok)
                preview_id = (
                    (verify_info or {}).get("marked_media_id")
                    or loc.artifacts.get("crosshair_preview_id")
                    or source_id
                )
                preview_path = str(self.media.get_path(preview_id))
                status = (
                    "ok"
                    if effective_ok
                    else ("error" if not loc.api_ok else "not_found")
                )
                total_cost = loc.cost_usd + float((verify_info or {}).get("cost_usd", 0.0))
                data = {
                    "found": loc.found,
                    "verified": verified_ok if verify_target else None,
                    "verification": verify_info,
                    "backend": loc.backend,
                    "point_norm": loc.point_norm,
                    "point_px": loc.point_px,
                    "confidence": loc.confidence,
                    "api_calls": loc.api_calls + (1 if verify_info else 0),
                    "input_tokens": loc.input_tokens + int((verify_info or {}).get("input_tokens", 0)),
                    "cost_usd": round(total_cost, 6),
                    "source_media_id": source_id,
                    "artifacts": {
                        **loc.artifacts,
                        **({"verify_mark_id": verify_info["marked_media_id"]} if (verify_info and verify_info.get("marked_media_id")) else {}),
                    },
                    "trace": loc.trace,
                }
                if effective_ok:
                    v_note = f", verify={verify_info['score']}" if verify_info else ""
                    summary = f"定位成功 norm={loc.point_norm} (conf={loc.confidence}{v_note})"
                elif loc.found and not verified_ok:
                    summary = f"标点复核未通过 norm={loc.point_norm} (score={(verify_info or {}).get('score')} < {verify_threshold})"
                else:
                    summary = f"未定位到：{locator.resolved_instruction()}"
                env = ResultEnvelope(
                    ok=effective_ok,
                    status=status,  # type: ignore[arg-type]
                    run_id=sp.run_id,
                    tool="locate",
                    error_code=(
                        None
                        if effective_ok
                        else (
                            "locate_api_error"
                            if not loc.api_ok
                            else ("target_verification_failed" if loc.found else "target_not_found")
                        )
                    ),
                    summary=summary,
                    data=data,
                    screenshot_id=preview_id,
                    screenshot_path=preview_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = status
                sp.summary = summary
                sp.output = data
                sp.artifacts = {"source_media_id": source_id, **data["artifacts"]}
                return env
            except NotImplementedStrategyError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="not_implemented",
                    run_id=sp.run_id,
                    tool="locate",
                    error_code=exc.error_code,
                    summary=str(exc),
                    data={"error": str(exc)},
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "not_implemented"
                sp.summary = env.summary
                sp.output = env.data
                return env
            except TocoError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=sp.run_id,
                    tool="locate",
                    error_code=exc.error_code,
                    summary=str(exc),
                    data={"error": str(exc)},
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "error"
                sp.summary = env.summary
                sp.output = env.data
                return env

    def run_python(
        self,
        code: str,
        *,
        media_id: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        allow_host_clock: bool = True,
    ) -> ResultEnvelope:
        """Execute isolated read-only Python for exact arithmetic, date math, and lossless image/color analysis.

        Automatically injects the lossless PNG screenshot (`img`, from `media_id` or latest snapshot)
        alongside `[0..1000]` helpers: `norm_to_px`, `px_to_norm`, `crop_norm`, `sample_rgb`,
        `sample_hex`, `rgb_distance`, stdlib math/date/regex, PIL, and numpy (if installed).
        Assign a `PIL.Image` to `out_img` to save and return a visual overlay artifact.
        """
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="run_python",
            input_data={
                "code": code[:2000],
                "code_len": len(code),
                "media_id": media_id,
                "timeout_s": timeout_s,
            },
        ) as sp:
            try:
                source_id = media_id
                img: Image.Image | None = None
                if source_id is not None:
                    img = self.media.load_image(source_id)
                else:
                    last = self._get_last_snapshot()
                    if last is not None:
                        source_id = last.media_id
                        try:
                            img = self.media.load_image(source_id)
                        except Exception:
                            img = None

                sb = execute_python_sandbox(
                    code,
                    image=img,
                    timeout_s=timeout_s,
                    allow_host_clock=allow_host_clock,
                )
                out_media_id: str | None = None
                out_media_path: str | None = None
                if sb.out_image is not None:
                    out_media_id, out_p, _ = self.media.save_image(sb.out_image, tag="py_out")
                    out_media_path = str(out_p)

                data: dict[str, Any] = {
                    "stdout": sb.stdout,
                    "result": sb.result,
                    "source_media_id": source_id,
                    "out_media_id": out_media_id,
                    "sandbox_duration_ms": sb.duration_ms,
                }
                if sb.error:
                    data["error"] = sb.error

                if sb.ok:
                    preview_txt = ""
                    if sb.result is not None:
                        preview_txt = f" result={sb.result!r}"[:100]
                    elif sb.stdout.strip():
                        first_line = sb.stdout.strip().splitlines()[0][:80]
                        preview_txt = f" stdout={first_line!r}"
                    img_note = f" + out_img={out_media_id}" if out_media_id else ""
                    summary = f"Python 沙箱执行成功 ({sb.duration_ms:.0f}ms){preview_txt}{img_note}"
                else:
                    first_err = (sb.error or "执行失败").strip().splitlines()[-1][:140]
                    summary = f"Python 沙箱执行失败：{first_err}"

                env = ResultEnvelope(
                    ok=sb.ok,
                    status="ok" if sb.ok else "error",
                    run_id=sp.run_id,
                    tool="run_python",
                    error_code=sb.error_code,
                    summary=summary,
                    data=data,
                    screenshot_id=out_media_id,
                    screenshot_path=out_media_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = env.status
                sp.summary = summary
                sp.output = data
                artifacts: dict[str, str] = {}
                if source_id:
                    artifacts["source_media_id"] = source_id
                if out_media_id:
                    artifacts["screenshot_id"] = out_media_id
                sp.artifacts = artifacts
                return env
            except TocoError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=sp.run_id,
                    tool="run_python",
                    error_code=exc.error_code,
                    summary=str(exc),
                    data={"error": str(exc)},
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "error"
                sp.summary = env.summary
                sp.output = env.data
                return env

    def record_video(
        self,
        *,
        duration_s: float = 8.0,
        fps: float = 2.0,
        max_edge: int = 720,
    ) -> ResultEnvelope:
        """Record a lightweight MP4 clip of the live screen across `duration_s` seconds.

        Captures frames via the active DeviceDriver (`screenshot()` loop paced to `fps`), so it
        works uniformly on hardware UVC capture cards (zero ADB), ADB/emulators, and fake drivers.
        """
        t0 = time.perf_counter()
        target_dur = max(0.5, min(30.0, float(duration_s)))
        target_fps = max(1.0, min(5.0, float(fps)))
        eff_max_edge = max(240, min(1280, int(max_edge)))
        with self.recorder.span(
            kind="tool",
            name="record_video",
            input_data={
                "duration_s": target_dur,
                "fps": target_fps,
                "max_edge": eff_max_edge,
            },
        ) as sp:
            try:
                frames: list[Image.Image] = []
                interval = 1.0 / target_fps
                with self.gate.acquire(reason="record_video"):
                    t_cap0 = time.monotonic()
                    deadline = t_cap0 + target_dur
                    next_tick = t_cap0
                    while True:
                        frames.append(self.driver.screenshot())
                        now = time.monotonic()
                        if now >= deadline and len(frames) >= 2:
                            break
                        next_tick += interval
                        sleep_for = min(next_tick - now, deadline - now)
                        if sleep_for > 0.005:
                            time.sleep(sleep_for)
                        elif now >= deadline:
                            if len(frames) >= 2:
                                break
                    actual_dur = max(0.25, time.monotonic() - t_cap0)
                    try:
                        fg = self.driver.foreground_app()
                    except Exception:
                        fg = {"package": None, "activity": None, "display_id": None}

                # Encode using actual effective FPS so playback duration matches real wall-clock time
                eff_fps = max(1.0, min(target_fps, len(frames) / actual_dur))
                video_id, video_path, video_sha, vmeta = self.media.save_video_frames(
                    frames,
                    fps=eff_fps,
                    max_edge=eff_max_edge,
                    tag="clip",
                )
                last_img = frames[-1]
                last_mid, last_path, last_sha = self.media.save_image(last_img, tag="after_video")
                snap = ObservationSnapshot(
                    media_id=last_mid,
                    image_path=str(last_path),
                    width=last_img.size[0],
                    height=last_img.size[1],
                    foreground_package=fg.get("package"),
                    foreground_activity=fg.get("activity"),
                    display_id=fg.get("display_id"),
                    frame_sha256=last_sha,
                )
                self._on_snapshot(snap)
                if self.frame_cache is not None:
                    self.frame_cache.put(last_img, snap)

                size_kb = round(vmeta["size_bytes"] / 1024.0, 1)
                data = {
                    "video_id": video_id,
                    "video_path": str(video_path),
                    "video_sha256": video_sha,
                    "mime_type": "video/mp4",
                    "duration_s": round(actual_dur, 2),
                    "target_duration_s": target_dur,
                    "frame_count": vmeta["frame_count"],
                    "effective_fps": vmeta["fps"],
                    "video_resolution": [vmeta["width"], vmeta["height"]],
                    "video_size_bytes": vmeta["size_bytes"],
                    "video_size_kb": size_kb,
                    "encoder": vmeta["encoder"],
                    "foreground_package": snap.foreground_package,
                    "foreground_activity": snap.foreground_activity,
                }
                summary = (
                    f"已录制 {actual_dur:.1f}s 屏幕视频 {video_id} "
                    f"({vmeta['frame_count']} 帧 @ {vmeta['fps']}fps, {size_kb} KB, {vmeta['width']}x{vmeta['height']})"
                )
                env = ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=sp.run_id,
                    tool="record_video",
                    summary=summary,
                    data=data,
                    screenshot_id=snap.media_id,
                    screenshot_path=snap.image_path,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "ok"
                sp.summary = summary
                sp.output = data
                sp.artifacts = {
                    "video_id": video_id,
                    "video_path": str(video_path),
                    "screenshot_id": snap.media_id,
                }
                return env
            except TocoError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=sp.run_id,
                    tool="record_video",
                    error_code=exc.error_code,
                    summary=str(exc),
                    data={"error": str(exc)},
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "error"
                sp.summary = env.summary
                sp.output = env.data
                return env

    def decide(
        self,
        question: str,
        *,
        choices: dict[str, str] | None = None,
        watch_box_norm: list[float] | None = None,
        media_id: str | None = None,
        threshold: float = 0.65,
    ) -> ResultEnvelope:
        """Ask Decision-1 a structured visual yes/no (`choices=None`) or multi-way `choice` question."""
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="decide",
            input_data={
                "question": question,
                "choices": list(choices.keys()) if choices else None,
                "watch_box_norm": watch_box_norm,
                "media_id": media_id,
            },
        ) as sp:
            try:
                if self.decision_client is None:
                    raise TocoValidationError("decide requires a configured DecisionClient")
                source_id = media_id
                if source_id is None:
                    with self.gate.acquire(reason="decide_capture"):
                        img = self.driver.screenshot()
                    source_id, path, _ = self.media.save_image(img, tag="decide_src")
                else:
                    img = self.media.load_image(source_id)
                    path = self.media.get_path(source_id)

                out = ask_decision(
                    self.decision_client,
                    img,
                    question=question,
                    choices=choices,
                    watch_box_norm=watch_box_norm,
                    threshold=threshold,
                    model=self.decision_model,
                    recorder=self.recorder,
                )
                ok = bool(out["api_ok"])
                if choices:
                    summary = f"视觉裁决 -> {out.get('choice')} (conf={out.get('confidence')})"
                else:
                    summary = f"视觉判断 -> {'是' if out.get('yes') else '否'} (score={out.get('score')}, thr={threshold})"
                env = ResultEnvelope(
                    ok=ok,
                    status="ok" if ok else "error",
                    run_id=sp.run_id,
                    tool="decide",
                    error_code=None if ok else "decision_api_error",
                    summary=summary,
                    data={**out, "source_media_id": source_id},
                    screenshot_id=source_id,
                    screenshot_path=str(path),
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = env.status
                sp.summary = summary
                sp.output = env.data
                sp.artifacts = {"screenshot_id": source_id}
                return env
            except TocoError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=sp.run_id,
                    tool="decide",
                    error_code=exc.error_code,
                    summary=str(exc),
                    data={"error": str(exc)},
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "error"
                sp.summary = env.summary
                sp.output = env.data
                return env

    def inspect_run(
        self,
        run_id: str = "latest",
        *,
        mode: Literal["children", "detail"] = "children",
        only_abnormal: bool = False,
    ) -> ResultEnvelope:
        """Progressive folder-style inspection over RunRecord trees."""
        t0 = time.perf_counter()
        try:
            payload = self.store.inspect_run(run_id, mode=mode, only_abnormal=only_abnormal)
            node = payload["node"]
            if mode == "children":
                summary = (
                    f"[{node['kind']}] {node['name']} ({node['status']}) "
                    f"共 {len(payload['children'])} 条直接子节点"
                )
            else:
                summary = f"详情 [{node['kind']}] {node['name']} ({node['status']})"
            return ResultEnvelope(
                ok=True,
                status="ok",
                run_id=node["run_id"],
                tool="inspect_run",
                summary=summary,
                data=payload,
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
        except TocoError as exc:
            return ResultEnvelope(
                ok=False,
                status="error",
                run_id=run_id,
                tool="inspect_run",
                error_code=exc.error_code,
                summary=str(exc),
                data={"error": str(exc)},
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

    def view_image(self, media_id: str) -> ResultEnvelope:
        """Return a stored media artifact by ID so upper-layer agents can inspect forensic images on demand."""
        t0 = time.perf_counter()
        try:
            path = self.media.get_path(media_id)
            im = self.media.load_image(media_id)
            return ResultEnvelope(
                ok=True,
                status="ok",
                run_id=self.recorder.current_parent_id,
                tool="view_image",
                summary=f"查看图像产物 {media_id} ({im.size[0]}x{im.size[1]})",
                data={"media_id": media_id, "width": im.size[0], "height": im.size[1]},
                screenshot_id=media_id,
                screenshot_path=str(path),
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
        except TocoError as exc:
            return ResultEnvelope(
                ok=False,
                status="error",
                run_id=self.recorder.current_parent_id,
                tool="view_image",
                error_code=exc.error_code,
                summary=str(exc),
                data={"error": str(exc)},
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

    def build_collage(
        self,
        media_ids: list[str],
        *,
        labels: list[str] | None = None,
        cols: int = 3,
    ) -> ResultEnvelope:
        """Stitch multiple keyframe media IDs into one compact collage image for L2 -> L3 handoff."""
        t0 = time.perf_counter()
        with self.recorder.span(
            kind="tool",
            name="build_collage",
            input_data={"media_ids": media_ids, "cols": cols},
        ) as sp:
            try:
                if not media_ids:
                    raise TocoValidationError("media_ids must be a non-empty list")
                frames: list[tuple[Image.Image, str]] = []
                for idx, mid in enumerate(media_ids):
                    lbl = labels[idx] if (labels and idx < len(labels)) else f"#{idx + 1} {mid[:14]}"
                    frames.append((self.media.load_image(mid), lbl))
                collage = build_keyframe_collage(frames, cols=cols)
                cid, cpath, _ = self.media.save_image(collage, tag="collage")
                data = {"media_ids": media_ids, "collage_id": cid, "size": list(collage.size)}
                summary = f"已拼接 {len(frames)} 帧关键画面 -> {cid}"
                env = ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=sp.run_id,
                    tool="build_collage",
                    summary=summary,
                    data=data,
                    screenshot_id=cid,
                    screenshot_path=str(cpath),
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "ok"
                sp.summary = summary
                sp.output = data
                sp.artifacts = {"screenshot_id": cid}
                return env
            except TocoError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=sp.run_id,
                    tool="build_collage",
                    error_code=exc.error_code,
                    summary=str(exc),
                    data={"error": str(exc)},
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
                sp.status = "error"
                sp.summary = env.summary
                sp.output = env.data
                return env

    def read_roadbook(
        self,
        name: str | None = None,
        *,
        tier: Literal["auto", "shipped", "local", "pending"] = "auto",
    ) -> ResultEnvelope:
        """List or read App/OS roadbooks on demand (loaded at conversation tail to preserve prefix cache)."""
        t0 = time.perf_counter()
        tier_dirs = {
            "local": self.knowledge_base_dir / "local",
            "shipped": self.knowledge_base_dir / "shipped",
            "pending": self.knowledge_base_dir / "local" / "pending",
        }
        if not name:
            listing: dict[str, list[str]] = {}
            for tname, d in tier_dirs.items():
                if d.is_dir():
                    listing[tname] = sorted(p.stem for p in d.glob("*.md"))
                else:
                    listing[tname] = []
            return ResultEnvelope(
                ok=True,
                status="ok",
                run_id=self.recorder.current_parent_id,
                tool="read_roadbook",
                summary=f"可用路书：{listing}",
                data={"roadbooks": listing},
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        safe = name.strip().removesuffix(".md")
        if "/" in safe or "\\" in safe or ".." in safe or not safe:
            return ResultEnvelope(
                ok=False,
                status="error",
                run_id=self.recorder.current_parent_id,
                tool="read_roadbook",
                error_code="validation_error",
                summary=f"非法路书名称：{name!r}",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        search_order = ["local", "shipped", "pending"] if tier == "auto" else [tier]
        for tname in search_order:
            cand = tier_dirs[tname] / f"{safe}.md"
            if cand.is_file():
                content = cand.read_text(encoding="utf-8")
                return ResultEnvelope(
                    ok=True,
                    status="ok",
                    run_id=self.recorder.current_parent_id,
                    tool="read_roadbook",
                    summary=f"已读取路书 [{tname}] {safe}.md ({len(content)} 字符)",
                    data={"tier": tname, "name": safe, "path": str(cand), "content": content},
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )

        return ResultEnvelope(
            ok=False,
            status="not_found",
            run_id=self.recorder.current_parent_id,
            tool="read_roadbook",
            error_code="roadbook_not_found",
            summary=f"未找到路书 {safe!r} (tier={tier})",
            data={"name": safe, "tier": tier},
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

    def write_roadbook(
        self,
        name: str,
        content: str,
        *,
        tier: Literal["local", "pending"] = "local",
    ) -> ResultEnvelope:
        """Create or update a local/pending App roadbook Markdown file (`shipped` tier is strictly read-only)."""
        t0 = time.perf_counter()
        if tier not in ("local", "pending"):
            return ResultEnvelope(
                ok=False,
                status="error",
                run_id=self.recorder.current_parent_id,
                tool="write_roadbook",
                error_code="validation_error",
                summary=f"不支持写入路书层级 {tier!r}（仅允许 'local' 或 'pending'，'shipped' 为内置只读）",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        safe = (name or "").strip().removesuffix(".md").strip()
        if (
            not safe
            or "/" in safe
            or "\\" in safe
            or ".." in safe
            or safe.startswith(".")
            or any(ch in safe for ch in ("\x00", "\n", "\r", ":", "*", "?", '"', "<", ">", "|"))
        ):
            return ResultEnvelope(
                ok=False,
                status="error",
                run_id=self.recorder.current_parent_id,
                tool="write_roadbook",
                error_code="validation_error",
                summary=f"非法路书名称：{name!r}",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        body = (content or "").strip()
        if not body:
            return ResultEnvelope(
                ok=False,
                status="error",
                run_id=self.recorder.current_parent_id,
                tool="write_roadbook",
                error_code="validation_error",
                summary="路书内容不能为空",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
        if len(body) > 32_000:
            return ResultEnvelope(
                ok=False,
                status="error",
                run_id=self.recorder.current_parent_id,
                tool="write_roadbook",
                error_code="validation_error",
                summary=f"路书内容过长（{len(body)} > 32000 字符），请保持精炼",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        target_dir = (
            self.knowledge_base_dir / "local"
            if tier == "local"
            else self.knowledge_base_dir / "local" / "pending"
        )
        target_dir.mkdir(parents=True, exist_ok=True)
        target = (target_dir / f"{safe}.md").resolve()
        if target.parent != target_dir.resolve():
            return ResultEnvelope(
                ok=False,
                status="error",
                run_id=self.recorder.current_parent_id,
                tool="write_roadbook",
                error_code="validation_error",
                summary=f"非法路书路径：{name!r}",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        existed = target.is_file()
        normalized = body + "\n"
        tmp = target_dir / f".{safe}.tmp"
        tmp.write_text(normalized, encoding="utf-8")
        tmp.replace(target)

        line_count = normalized.count("\n")
        action_label = "已更新" if existed else "已创建"
        return ResultEnvelope(
            ok=True,
            status="ok",
            run_id=self.recorder.current_parent_id,
            tool="write_roadbook",
            summary=f"{action_label}路书 [{tier}] {safe}.md（{line_count} 行，{len(normalized)} 字符）",
            data={
                "tier": tier,
                "name": safe,
                "path": str(target),
                "chars": len(normalized),
                "lines": line_count,
                "created": not existed,
            },
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

    def note(
        self,
        action: Literal["read", "append", "set_goal", "set_plan", "clear"] = "read",
        *,
        content: str | None = None,
        items: list[str] | None = None,
    ) -> ResultEnvelope:
        """Lightweight optional TaskState scratchpad (no mandatory per-step ticking)."""
        t0 = time.perf_counter()
        state = self.store.get_task_state(self.recorder.session_id)
        if action == "append":
            if content and content.strip():
                state.notes.append(content.strip())
                self.store.save_task_state(state)
        elif action == "set_goal":
            state.goal = (content or "").strip()
            self.store.save_task_state(state)
        elif action == "set_plan":
            state.plan = [str(x).strip() for x in (items or []) if str(x).strip()]
            self.store.save_task_state(state)
        elif action == "clear":
            state.notes = []
            state.plan = []
            self.store.save_task_state(state)
        elif action != "read":
            return ResultEnvelope(
                ok=False,
                status="error",
                run_id=self.recorder.current_parent_id,
                tool="note",
                error_code="validation_error",
                summary=f"未知 note 操作：{action!r}",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        return ResultEnvelope(
            ok=True,
            status="ok",
            run_id=self.recorder.current_parent_id,
            tool="note",
            summary=f"TaskState ({state.status}): {len(state.notes)} 条便签, {len(state.plan)} 项计划",
            data=state.model_dump(),
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
