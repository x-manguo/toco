"""Shell A Stdio MCP Server exposing Toco tools with structured JSON + ImageContent."""
from __future__ import annotations

import json
import os
from typing import Any, Literal

from mcp import types as mcp_types
from mcp.server.mcpserver import MCPServer

from toco.config import TocoSettings
from toco.core.types import A3Spec, Locator, ResultEnvelope, TocoValidationError
from toco.runtime.controller import TocoRuntime


def _build_locator(
    *,
    kind: Literal["vision", "coord", "ocr", "local_model"] = "vision",
    visual_appearance: str | None = None,
    relative_anchor: str | None = None,
    click_target_hint: str | None = None,
    instruction: str | None = None,
    x: float | None = None,
    y: float | None = None,
    coord_frame: str | None = None,
    ocr_text: str | None = None,
) -> Locator:
    effective_kind = kind
    if (
        kind == "vision"
        and x is not None
        and y is not None
        and not visual_appearance
        and not relative_anchor
        and not instruction
    ):
        effective_kind = "coord"

    a3 = None
    if visual_appearance and relative_anchor:
        a3 = A3Spec(
            visual_appearance=visual_appearance,
            relative_anchor=relative_anchor,
            click_target_hint=click_target_hint,
        )
    elif visual_appearance and not instruction:
        instruction = visual_appearance

    try:
        return Locator(
            kind=effective_kind,
            a3=a3,
            instruction=instruction,
            x=x,
            y=y,
            coord_frame=coord_frame,
            ocr_text=ocr_text,
        )
    except Exception as exc:
        raise TocoValidationError(str(exc)) from exc


# Raw capture-resolution pixel keys stripped from LLM-facing MCP responses so the agent operates
# exclusively in unified [0..1000] normalized space (full pixel telemetry remains in SQLite run_records
# and is still exposed via `inspect_run` / `doctor`).
_LLM_STRIP_PIXEL_KEYS: frozenset[str] = frozenset(
    {
        "point_px",
        "chip_point_px",
        "start_px",
        "end_px",
        "box_px",
        "cur_px",
        "next_px",
        "from_px",
        "to_px",
        "step_px",
        "screen_size",
        "width",
        "height",
        "crop_size",
        "roi2",
        "center_pt",
        "pt",
    }
)


def _strip_pixel_fields(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_pixel_fields(v) for k, v in obj.items() if k not in _LLM_STRIP_PIXEL_KEYS}
    if isinstance(obj, list):
        return [_strip_pixel_fields(v) for v in obj]
    return obj


def _envelope_to_mcp_content(
    runtime: TocoRuntime,
    env: ResultEnvelope,
    *,
    include_image: bool = True,
    strip_raw_pixels: bool = True,
    preserve_full_resolution: bool = False,
) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
    payload = env.model_dump(exclude_none=True)
    if strip_raw_pixels:
        payload = _strip_pixel_fields(payload)
    items: list[mcp_types.TextContent | mcp_types.ImageContent] = [
        mcp_types.TextContent(
            type="text",
            text=json.dumps(payload, ensure_ascii=False, indent=2),
        )
    ]
    if include_image and env.screenshot_id:
        try:
            b64, mime = runtime.media.encode_for_mcp(
                env.screenshot_id,
                max_edge=0 if preserve_full_resolution else runtime.settings.mcp_image_max_edge,
                fmt="png" if preserve_full_resolution else runtime.settings.mcp_image_format,
                jpeg_quality=runtime.settings.mcp_jpeg_quality,
                max_bytes=0 if preserve_full_resolution else runtime.settings.mcp_image_max_bytes,
            )
            items.append(mcp_types.ImageContent(type="image", data=b64, mimeType=mime))
        except Exception:
            pass
    return items


def _supervision_locked_envelope(rt: TocoRuntime, tool_name: str, lock_pkt: dict[str, Any]) -> ResultEnvelope:
    return ResultEnvelope(
        ok=False,
        status="blocked",
        run_id=rt.recorder.current_parent_id,
        tool=tool_name,
        error_code="SUBTASK_LOCKED",
        summary=(
            f"子任务已处于 {lock_pkt.get('status')} 软锁状态（trigger={lock_pkt.get('trigger')}），"
            "已拦截本次操作。请立刻停止操作并把 data.supervision 回执发给上级 L3（严禁自行解锁）。"
        ),
        data={"supervision": lock_pkt},
    )


def _record_supervised_step(
    rt: TocoRuntime,
    env: ResultEnvelope,
    *,
    tool_name: str,
    args_brief: str,
    intent: str | None = None,
) -> ResultEnvelope:
    if not env.ok or not rt.supervisor.is_active():
        return env
    before_id = env.data.get("before_screenshot_id")
    after_id = env.screenshot_id
    before_img = None
    after_img = None
    if before_id:
        try:
            before_img = rt.media.load_image(str(before_id))
        except Exception:
            before_img = None
    if after_id:
        try:
            after_img = rt.media.load_image(str(after_id))
        except Exception:
            after_img = None

    point_norm = env.data.get("point_norm")
    start_norm = env.data.get("start_norm")
    end_norm = env.data.get("end_norm")
    sup = rt.supervisor.record_step(
        tool=tool_name,
        args_brief=args_brief,
        intent=intent or "",
        before_img=before_img,
        after_img=after_img,
        before_media_id=str(before_id) if before_id else None,
        after_media_id=str(after_id) if after_id else None,
        point_norm=point_norm if isinstance(point_norm, (list, tuple)) and len(point_norm) == 2 else None,
        start_norm=start_norm if isinstance(start_norm, (list, tuple)) and len(start_norm) == 2 else None,
        end_norm=end_norm if isinstance(end_norm, (list, tuple)) and len(end_norm) == 2 else None,
        run_id=env.run_id,
    )
    if sup.get("active"):
        env.data["supervision"] = sup
        if sup.get("triggered"):
            kind = str(sup.get("kind") or "escalate")
            env.status = "checkpoint" if kind == "checkpoint" else "escalate"
            pkt = sup.get("packet") or {}
            env.summary = (
                f"{env.summary} | [{kind.upper()}] 已触发挂起（{pkt.get('trigger')}），"
                "写工具已软锁。请立即停止操作并将 data.supervision.packet 原样回报给上级 L3。"
            )
    return env


def build_mcp_server(runtime: TocoRuntime | None = None) -> MCPServer:
    """Construct the Toco MCPServer wired to a TocoRuntime instance."""
    if runtime is None:
        # Long-lived stdio MCP server serves many consecutive tasks; disable the per-session
        # hard step cap by default unless explicitly configured via TOCO_MAX_SESSION_STEPS.
        mcp_settings = TocoSettings(
            max_session_steps=0 if not os.environ.get("TOCO_MAX_SESSION_STEPS", "").strip() else 80,
            max_session_cost_usd=5.0 if not os.environ.get("TOCO_MAX_SESSION_COST_USD", "").strip() else 1.0,
        )
        rt = TocoRuntime(mcp_settings, session_title="toco_mcp_session")
    else:
        rt = runtime
    server = MCPServer(
        name="toco-mobile",
        instructions=(
            "Toco Android GUI Agent MCP Server. "
            "All coordinates, boxes, and distances use unified [0..1000] x [0..1000] normalized space "
            "(top-left [0,0], bottom-right [1000,1000]; never assume or convert raw device pixels). "
            "Use structured A3 descriptions (`visual_appearance` + `relative_anchor` + optional `click_target_hint`) "
            "for visual tapping. Tools NEVER silently dismiss popups; judge popups from the returned screenshot. "
            "Use `inspect_run(run_id, mode='children'|'detail')` and `view_image(media_id)` for progressive log forensics."
        ),
    )

    @server.tool(structured_output=False)
    def doctor(probe_gemini: bool = False) -> list[mcp_types.TextContent]:
        """检查 ADB 设备绑定、屏幕锁、剪贴板桥接、Gemini API 密钥与本地数据库状态。"""
        rep = rt.doctor(probe_gemini=probe_gemini)
        return [mcp_types.TextContent(type="text", text=json.dumps(rep, ensure_ascii=False, indent=2))]

    @server.tool(structured_output=False)
    def observe() -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """获取当前手机最新截图与前台 App 信息（只读无副作用）。"""
        return _envelope_to_mcp_content(rt, rt.readonly.observe())

    @server.tool(structured_output=False)
    def tap(
        visual_appearance: str | None = None,
        relative_anchor: str | None = None,
        click_target_hint: str | None = None,
        instruction: str | None = None,
        x: float | None = None,
        y: float | None = None,
        coord_frame: str | None = None,
        kind: Literal["vision", "coord", "ocr", "local_model"] = "vision",
        ocr_text: str | None = None,
        verify_target: bool = False,
        wait_after_s: float = 0.45,
        intent: str | None = None,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """定位并点击控件，返回点击后的最新截图。传 `(x, y)` 可配合 `coord_frame`（由 `crop_zoom` 返回的 `screenshot_id`）直接报局部放大图内的 `[0..1000]` 坐标，由工具自动高精度还原为全屏落点。可选 `verify_target=True` 在真正点击前打洋红十字准星让 Decision-1 复核落点。子智能体协同模式下建议顺手填写简短 `intent`（≤20 字当前意图）供 L3 黑匣子取证。"""
        lock_pkt = rt.supervisor.check_write_allowed()
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "tap", lock_pkt), include_image=False)
        try:
            loc = _build_locator(
                kind=kind,
                visual_appearance=visual_appearance,
                relative_anchor=relative_anchor,
                click_target_hint=click_target_hint,
                instruction=instruction,
                x=x,
                y=y,
                coord_frame=coord_frame,
                ocr_text=ocr_text,
            )
            env = rt.actions.tap(loc, wait_after_s=wait_after_s, verify_target=verify_target)
            brief = f"{x},{y}" if (x is not None and y is not None) else (visual_appearance or instruction or "")[:40]
            env = _record_supervised_step(rt, env, tool_name="tap", args_brief=brief, intent=intent)
        except TocoValidationError as exc:
            env = ResultEnvelope(
                ok=False,
                status="error",
                run_id=rt.recorder.current_parent_id,
                tool="tap",
                error_code=exc.error_code,
                summary=str(exc),
            )
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def double_tap(
        visual_appearance: str | None = None,
        relative_anchor: str | None = None,
        click_target_hint: str | None = None,
        instruction: str | None = None,
        x: float | None = None,
        y: float | None = None,
        coord_frame: str | None = None,
        kind: Literal["vision", "coord", "ocr", "local_model"] = "vision",
        interval_ms: int = 80,
        wait_after_s: float = 0.45,
        intent: str | None = None,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """定位并双击控件（一步完成，确保两次点击在系统双击判定窗口内），返回操作后最新截图。传 `(x, y)` 时支持 `coord_frame` 报放大图局部坐标。可选 `intent` 记录简短操作意图。"""
        lock_pkt = rt.supervisor.check_write_allowed()
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "double_tap", lock_pkt), include_image=False)
        try:
            loc = _build_locator(
                kind=kind,
                visual_appearance=visual_appearance,
                relative_anchor=relative_anchor,
                click_target_hint=click_target_hint,
                instruction=instruction,
                x=x,
                y=y,
                coord_frame=coord_frame,
            )
            env = rt.actions.double_tap(loc, interval_ms=interval_ms, wait_after_s=wait_after_s)
            brief = f"{x},{y}" if (x is not None and y is not None) else (visual_appearance or instruction or "")[:40]
            env = _record_supervised_step(rt, env, tool_name="double_tap", args_brief=brief, intent=intent)
        except TocoValidationError as exc:
            env = ResultEnvelope(
                ok=False,
                status="error",
                run_id=rt.recorder.current_parent_id,
                tool="double_tap",
                error_code=exc.error_code,
                summary=str(exc),
            )
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def long_press(
        visual_appearance: str | None = None,
        relative_anchor: str | None = None,
        click_target_hint: str | None = None,
        instruction: str | None = None,
        x: float | None = None,
        y: float | None = None,
        coord_frame: str | None = None,
        kind: Literal["vision", "coord", "ocr", "local_model"] = "vision",
        duration_ms: int = 800,
        wait_after_s: float = 0.45,
        intent: str | None = None,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """定位并长按控件，返回操作后最新截图。传 `(x, y)` 时支持 `coord_frame`（`crop_zoom` 的 `screenshot_id`）直接报放大图局部坐标。可选 `intent` 记录简短操作意图。"""
        lock_pkt = rt.supervisor.check_write_allowed()
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "long_press", lock_pkt), include_image=False)
        try:
            loc = _build_locator(
                kind=kind,
                visual_appearance=visual_appearance,
                relative_anchor=relative_anchor,
                click_target_hint=click_target_hint,
                instruction=instruction,
                x=x,
                y=y,
                coord_frame=coord_frame,
            )
            env = rt.actions.long_press(loc, duration_ms=duration_ms, wait_after_s=wait_after_s)
            brief = f"{x},{y}" if (x is not None and y is not None) else (visual_appearance or instruction or "")[:40]
            env = _record_supervised_step(rt, env, tool_name="long_press", args_brief=brief, intent=intent)
        except TocoValidationError as exc:
            env = ResultEnvelope(
                ok=False,
                status="error",
                run_id=rt.recorder.current_parent_id,
                tool="long_press",
                error_code=exc.error_code,
                summary=str(exc),
            )
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def swipe(
        direction: Literal["up", "down", "left", "right"] | None = None,
        distance: float = 0.5,
        start_x: float | None = None,
        start_y: float | None = None,
        end_x: float | None = None,
        end_y: float | None = None,
        duration_ms: int = 350,
        wait_after_s: float = 0.45,
        intent: str | None = None,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """滑动屏幕：可传方向 direction ('up'/'down'/'left'/'right') 或传归一化起止坐标 [0..1000]。注意 direction 表示手指移动方向而非页面滚动方向——例如向下浏览下方更多内容请传 direction='up'（手指从下往上推），回到顶部请传 direction='down'（手指从上往下拉）。列表浏览保持默认 duration_ms=350（刹车式慢滑零过冲）；拉应用抽屉/下拉通知栏等系统手势建议传 duration_ms=160（快滑一拉到位）。可选 `intent` 记录简短操作意图。"""
        lock_pkt = rt.supervisor.check_write_allowed()
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "swipe", lock_pkt), include_image=False)
        env = rt.actions.swipe(
            start_x=start_x,
            start_y=start_y,
            end_x=end_x,
            end_y=end_y,
            direction=direction,
            distance=distance,
            duration_ms=duration_ms,
            wait_after_s=wait_after_s,
        )
        brief = direction if direction else f"{start_x},{start_y}->{end_x},{end_y}"
        env = _record_supervised_step(rt, env, tool_name="swipe", args_brief=str(brief), intent=intent)
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def type_text(
        text: str,
        method: Literal["gboard_chip", "clipboard_ctrl_v", "clipboard", "typing"] = "gboard_chip",
        visual_appearance: str | None = None,
        relative_anchor: str | None = None,
        click_target_hint: str | None = None,
        instruction: str | None = None,
        x: float | None = None,
        y: float | None = None,
        coord_frame: str | None = None,
        clear_first: bool = False,
        press_enter: bool = False,
        hide_keyboard: bool = False,
        wait_after_s: float = 0.35,
        intent: str | None = None,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """向输入框输入文本（显式开关由模型决策，绝不后台静默切换）：
        - `gboard_chip`（默认，亦为 `clipboard` 默认）：局域网写剪贴板 + 等待 Gboard 顶部建议条刷新 + Decision-1 精准点击居中建议胶囊（纯触控，支持中文/emoji/多行/URL）。
        - `clipboard_ctrl_v`：局域网写剪贴板 + 发送 Ctrl+V（适合键盘未展开或非 Gboard 场景）。
        - `typing`：预留模拟逐字打字接口（M0 暂未启用）。
        提示：软键盘展开时，屏幕上半部可见输入框仍可直接点击，也可在屏幕上半部直接滑动，无需每填一个框就收键盘；仅当底部字段或按钮被键盘挡住时可显式传 `hide_keyboard=True`（安全检测键盘可见后才收起，避免误退页面）。可选 `intent` 记录简短操作意图。
        """
        lock_pkt = rt.supervisor.check_write_allowed()
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "type_text", lock_pkt), include_image=False)
        loc = None
        if any(v is not None for v in (visual_appearance, relative_anchor, instruction, x, y)):
            try:
                loc = _build_locator(
                    visual_appearance=visual_appearance,
                    relative_anchor=relative_anchor,
                    click_target_hint=click_target_hint,
                    instruction=instruction,
                    x=x,
                    y=y,
                    coord_frame=coord_frame,
                )
            except TocoValidationError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=rt.recorder.current_parent_id,
                    tool="type_text",
                    error_code=exc.error_code,
                    summary=str(exc),
                )
                return _envelope_to_mcp_content(rt, env, include_image=False)
        env = rt.actions.type_text(
            text,
            method=method,
            locator=loc,
            clear_first=clear_first,
            press_enter=press_enter,
            hide_keyboard=hide_keyboard,
            wait_after_s=wait_after_s,
        )
        env = _record_supervised_step(rt, env, tool_name="type_text", args_brief=repr(text[:36]), intent=intent)
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def press_key(
        key: str,
        wait_after_s: float = 0.35,
        intent: str | None = None,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """发送系统按键：back / home / enter / recent / delete / escape / volume_up / volume_down 等。可选 `intent` 记录简短操作意图。"""
        lock_pkt = rt.supervisor.check_write_allowed()
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "press_key", lock_pkt), include_image=False)
        env = rt.actions.press_key(key, wait_after_s=wait_after_s)
        env = _record_supervised_step(rt, env, tool_name="press_key", args_brief=key, intent=intent)
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def wait(seconds: float = 1.0, intent: str | None = None) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """等待页面加载或动画结束，并返回刷新后的最新截图。可选 `intent` 记录简短意图。"""
        lock_pkt = rt.supervisor.check_write_allowed()
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "wait", lock_pkt), include_image=False)
        env = rt.actions.wait(seconds=seconds)
        env = _record_supervised_step(rt, env, tool_name="wait", args_brief=f"{seconds}s", intent=intent)
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def locate(
        visual_appearance: str | None = None,
        relative_anchor: str | None = None,
        click_target_hint: str | None = None,
        instruction: str | None = None,
        x: float | None = None,
        y: float | None = None,
        coord_frame: str | None = None,
        kind: Literal["vision", "coord", "ocr", "local_model"] = "vision",
        ocr_text: str | None = None,
        media_id: str | None = None,
        verify_target: bool = False,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """只定位不点击，返回归一化坐标、置信度与落点十字预览图（传 `(x, y)` 时亦支持 `coord_frame` 复核放大图映射落点；可选 `verify_target=True` 让 Decision-1 标点复核）。"""
        try:
            loc = _build_locator(
                kind=kind,
                visual_appearance=visual_appearance,
                relative_anchor=relative_anchor,
                click_target_hint=click_target_hint,
                instruction=instruction,
                x=x,
                y=y,
                coord_frame=coord_frame,
                ocr_text=ocr_text,
            )
            env = rt.readonly.locate(loc, media_id=media_id, verify_target=verify_target)
        except TocoValidationError as exc:
            env = ResultEnvelope(
                ok=False,
                status="error",
                run_id=rt.recorder.current_parent_id,
                tool="locate",
                error_code=exc.error_code,
                summary=str(exc),
            )
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def decide(
        question: str,
        choices: dict[str, str] | None = None,
        watch_box_norm: list[float] | None = None,
        media_id: str | None = None,
        threshold: float = 0.65,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """直接调用 Decision-1 对当前（或指定）画面做一次轻量视觉裁决：传 `choices={选项:描述}` 做单选，不传则做是非判断（`noul`）。"""
        env = rt.readonly.decide(
            question,
            choices=choices,
            watch_box_norm=watch_box_norm,
            media_id=media_id,
            threshold=threshold,
        )
        return _envelope_to_mcp_content(rt, env, include_image=False)

    @server.tool(structured_output=False)
    def crop_zoom(
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        media_id: str | None = None,
        upscale_to: int = 800,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """按归一化区域 [x0, y0, x1, y1] (0..1000) 裁切并高清放大。适用于读取 PDF/网页中的密集数据表、小字数值，以及精准定位细小控件、紧凑列表或地图标点（避免在整屏缩略图上盲读小字或点偏）。返回的 `screenshot_id` 可直接作为 `coord_frame` 传给 `tap`/`long_press`/`type_text`/`touch_down`/`touch_move`，直接报该放大图内的 `[0..1000]` 局部坐标（亦支持对放大图传 `media_id` 连续二次放大）。"""
        env = rt.readonly.crop_zoom([x0, y0, x1, y1], media_id=media_id, upscale_to=upscale_to)
        return _envelope_to_mcp_content(rt, env, preserve_full_resolution=True)

    @server.tool(structured_output=False)
    def record_video(
        duration_s: float = 8.0,
        fps: float = 2.0,
        max_edge: int = 720,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """录制一段屏幕实时视频（轻量化 H.264 MP4，支持 0.5..30 秒，默认 8 秒 @ 2fps），返回 `video_id`、`video_path`（可直接用支持视频的读图/多模态工具查看）以及录制结束时的最新截图。适用于观察正在播放的短视频、滚动字幕、闪现 Toast 或复杂动画过程。"""
        env = rt.readonly.record_video(duration_s=duration_s, fps=fps, max_edge=max_edge)
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def run_python(
        code: str,
        media_id: str | None = None,
        timeout_s: float = 5.0,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """受控只读 Python 计算与图像分析小工具箱（零副作用、独立短超时子进程、禁止网络/写盘/系统命令）。
        适用场景：复杂算术与金额汇总、日期推算、正则提取、以及对无损截图做精确 RGB/Hex 取色与色差匹配、像素几何分析。
        自动预注入最新截图（或指定 `media_id`）的无损 PIL 对象 `img`，以及 `[0..1000]` 辅助函数：
        - `sample_rgb(x, y, radius=2)` / `sample_hex(x, y, radius=2)`：按归一化坐标取中位 RGB 或 `#rrggbb`
        - `rgb_distance(rgb1, rgb2)`：计算感知色差（越小越接近，0 为完全一致）
        - `crop_norm(x0, y0, x1, y1)` / `norm_to_px(x, y)` / `px_to_norm(px, py)`
        - 预导入 `math`, `statistics`, `Decimal`, `datetime`, `calendar`, `re`, `json`, `colorsys`, `PIL.Image/ImageDraw/ImageStat/ImageChops`, `np`(若已装)
        输出方式：`print(...)` 捕获到 `stdout`，赋值给 `result` 返回结构化结果，赋值给 `out_img`（PIL.Image）自动存盘并返回可视化图。
        """
        env = rt.readonly.run_python(code, media_id=media_id, timeout_s=timeout_s)
        return _envelope_to_mcp_content(
            rt,
            env,
            include_image=bool(env.screenshot_id),
            preserve_full_resolution=True,
        )

    @server.tool(structured_output=False)
    def touch_down(
        visual_appearance: str | None = None,
        relative_anchor: str | None = None,
        click_target_hint: str | None = None,
        instruction: str | None = None,
        x: float | None = None,
        y: float | None = None,
        coord_frame: str | None = None,
        kind: Literal["vision", "coord", "ocr", "local_model"] = "vision",
        hold_wait_s: float = 0.55,
        ttl_ms: int = 60000,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """流式触控：按下并保持按住目标（不抬起），返回 `touch_id` 与按住后的实时截图（自带 TTL 自动抬起防卡死）。支持 `coord_frame` 报放大图局部坐标。"""
        try:
            loc = _build_locator(
                kind=kind,
                visual_appearance=visual_appearance,
                relative_anchor=relative_anchor,
                click_target_hint=click_target_hint,
                instruction=instruction,
                x=x,
                y=y,
                coord_frame=coord_frame,
            )
            env = rt.actions.touch_down(loc, hold_wait_s=hold_wait_s, ttl_ms=ttl_ms)
        except TocoValidationError as exc:
            env = ResultEnvelope(
                ok=False,
                status="error",
                run_id=rt.recorder.current_parent_id,
                tool="touch_down",
                error_code=exc.error_code,
                summary=str(exc),
            )
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def touch_move(
        touch_id: str,
        waypoints: list[list[float]] | None = None,
        direction: Literal["up", "up_right", "right", "down_right", "down", "down_left", "left", "up_left"] | None = None,
        toward_norm: list[float] | None = None,
        distance_norm: float | None = None,
        visual_appearance: str | None = None,
        relative_anchor: str | None = None,
        click_target_hint: str | None = None,
        instruction: str | None = None,
        x: float | None = None,
        y: float | None = None,
        coord_frame: str | None = None,
        dx_norm: float | None = None,
        dy_norm: float | None = None,
        steps: int = 3,
        wait_after_s: float = 0.25,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """流式触控：在不抬起手指的前提下移动，支持 4 种自然寻址（全部统一使用 [0..1000] 归一化坐标系，每走一步立即返回截图供主模型决定下一步）：
        1. 多拐点路径：`waypoints=[[x1,y1], ...]`（可尾部附带 A3 终点定位）。
        2. 8 方向步进：`direction` (`up/up_right/right/down_right/down/down_left/left/up_left`) + `distance_norm`（按屏幕短边=1000 等距换算，横竖斜 8 方向物理步长一致，默认 80）。
        3. 朝参考目标推进指定步长：`toward_norm=[x,y]`（或 A3 + `distance_norm`）沿连线前进一段而不一步冲过头。
        4. 直达定位点或相对微调：`visual_appearance`+`relative_anchor` / `(x,y)`（可配 `coord_frame` 放大图局部坐标） / `(dx_norm, dy_norm)`。
        """
        loc = None
        toward: Locator | list[float] | None = toward_norm
        if any(v is not None for v in (visual_appearance, relative_anchor, instruction, x, y)):
            try:
                loc = _build_locator(
                    visual_appearance=visual_appearance,
                    relative_anchor=relative_anchor,
                    click_target_hint=click_target_hint,
                    instruction=instruction,
                    x=x,
                    y=y,
                    coord_frame=coord_frame,
                )
            except TocoValidationError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=rt.recorder.current_parent_id,
                    tool="touch_move",
                    error_code=exc.error_code,
                    summary=str(exc),
                )
                return _envelope_to_mcp_content(rt, env, include_image=False)
        # If caller gave target A3 + bounded distance (without waypoints/direction), advance TOWARD that target!
        if loc is not None and toward is None and not waypoints and direction is None and distance_norm is not None:
            toward = loc
            loc = None
        env = rt.actions.touch_move(
            touch_id,
            locator=loc,
            waypoints=waypoints,
            direction=direction,
            toward=toward,
            distance_norm=distance_norm,
            dx_norm=dx_norm,
            dy_norm=dy_norm,
            steps=steps,
            wait_after_s=wait_after_s,
        )
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def move_until(
        touch_id: str,
        goal: str,
        axis: Literal["horizontal", "vertical", "free", "steer"] = "horizontal",
        advance_direction: Literal["auto", "right", "left", "up", "down"] | None = None,
        under_condition: str | None = None,
        aligned_condition: str | None = None,
        over_condition: str | None = None,
        steer_hint: str | None = None,
        step_sizes_norm: dict[str, float] | None = None,
        visual_mode: Literal["horizontal", "vertical", "rotation", "scale", "level", "custom"] | None = None,
        visual_appearance: str | None = None,
        relative_anchor: str | None = None,
        click_target_hint: str | None = None,
        watch_box_norm: list[float] | None = None,
        step_norm: float = 140.0,
        slight_step_norm: float = 42.0,
        min_step_norm: float = 10.0,
        bracket_tol_norm: float = 14.0,
        probe_step_norm: float = 75.0,
        max_iters: int = 10,
        release: bool = False,
        wait_after_move_s: float = 0.25,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """流式触控视觉闭环：由上层自由编写给 Decision-1 的视觉判定条件，支持 3 种模式：
        - **1D 连续精密校准**（`axis='horizontal'|'vertical'`, `advance_direction='auto'`）：手写 `under_condition` / `aligned_condition` / `over_condition`，自动试探辨向 + 二分夹逼。
        - **2D 自由平面贴靠**（`axis='free'`）：定位目标 + 平滑滑入 + 局部高清复核 `aligned_condition`。
        - **2D 8方向 × 3档步长实时导航**（`axis='steer'`）：画面自动叠加当前手指标记与已走轨迹，每步由 Decision-1 决策 8 方向（或 `arrived`/`blocked`）与 `large/medium/small` 步长（可自定义归一化 `step_sizes_norm`，默认 `{"large": 222, "medium": 120, "small": 48}`），配合 `steer_hint` 与 `aligned_condition` 实现动态微调。
        """
        loc = None
        if visual_appearance or relative_anchor:
            try:
                loc = _build_locator(
                    visual_appearance=visual_appearance,
                    relative_anchor=relative_anchor,
                    click_target_hint=click_target_hint,
                )
            except TocoValidationError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=rt.recorder.current_parent_id,
                    tool="move_until",
                    error_code=exc.error_code,
                    summary=str(exc),
                )
                return _envelope_to_mcp_content(rt, env, include_image=False)
        env = rt.actions.move_until(
            touch_id,
            goal,
            axis=axis,
            advance_direction=advance_direction,
            under_condition=under_condition,
            aligned_condition=aligned_condition,
            over_condition=over_condition,
            steer_hint=steer_hint,
            step_sizes_norm=step_sizes_norm,
            visual_mode=visual_mode,
            target_locator=loc,
            watch_box_norm=watch_box_norm,
            step_norm=step_norm,
            slight_step_norm=slight_step_norm,
            min_step_norm=min_step_norm,
            bracket_tol_norm=bracket_tol_norm,
            probe_step_norm=probe_step_norm,
            max_iters=max_iters,
            release=release,
            wait_after_move_s=wait_after_move_s,
        )
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def run_plan(
        steps: list[dict[str, Any]],
        name: str = "plan",
        stop_on_error: bool = True,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """声明式多步路书与视觉反馈编排器：一次下发多步操作，在本地由 Decision-1 实时复核/循环/分支路由，遇任何审计不符或 bailout 立即刹车并把关键帧拼图 + 现场截图交回主模型。
        支持 4 种积木：
        - `{"op": "do", "action": "tap|swipe|...|touch_down|move_until", "args": {...}, "verify_target": true, "expect": "事后视觉审计条件"}`
        - `{"op": "repeat_until", "until": "终止条件", "max_iters": 6, "do": {"action": "swipe", "args": {"direction": "up"}}}`
        - `{"op": "branch", "prompt": "判断情况", "cases": {"分支名": {"when": "画面特征", "then": [...或 "bailout"]}}}`
        - `{"op": "assert", "expect": "检查点条件"}`
        """
        env = rt.planner.run_plan(steps, name=name, stop_on_error=stop_on_error)
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def touch_up(
        touch_id: str | None = None,
        cancel: bool = False,
        wait_after_s: float = 0.40,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """流式触控：抬起（或取消）当前按住的手指，并返回松手后的最终截图。"""
        return _envelope_to_mcp_content(rt, rt.actions.touch_up(touch_id, cancel=cancel, wait_after_s=wait_after_s))

    @server.tool(structured_output=False)
    def need_human(
        reason: str,
        instruction: str,
        category: Literal["auth", "otp", "captcha", "payment", "general"] = "general",
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """挂起等待人工接管（密码、验证码、人机校验、支付确认或高风险弹窗）。"""
        env = rt.actions.need_human(reason=reason, instruction=instruction, category=category)
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def inspect_run(
        run_id: str = "latest",
        mode: Literal["children", "detail"] = "children",
        only_abnormal: bool = False,
    ) -> list[mcp_types.TextContent]:
        """渐进式文件夹日志审计：mode='children' 列出子节点摘要，mode='detail' 查看单节点输入输出与产物 ID。"""
        env = rt.readonly.inspect_run(run_id, mode=mode, only_abnormal=only_abnormal)
        return _envelope_to_mcp_content(rt, env, include_image=False, strip_raw_pixels=False)

    @server.tool(structured_output=False)
    def view_image(media_id: str) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """按 media_id 调阅历史截图、定位网格图或落点十字预览图。"""
        return _envelope_to_mcp_content(rt, rt.readonly.view_image(media_id), preserve_full_resolution=True)

    @server.tool(structured_output=False)
    def build_collage(
        media_ids: list[str],
        labels: list[str] | None = None,
        cols: int = 3,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """将多帧关键截图拼接成一张带标签的网格大图，便于 L2 向 L3 精简汇报。"""
        env = rt.readonly.build_collage(media_ids, labels=labels, cols=cols)
        return _envelope_to_mcp_content(rt, env, preserve_full_resolution=True)

    @server.tool(structured_output=False)
    def read_roadbook(
        name: str | None = None,
        tier: Literal["auto", "shipped", "local", "pending"] = "auto",
    ) -> list[mcp_types.TextContent]:
        """按需列出或读取路书文档（末尾按需读取，不破坏提示词前缀缓存）。"""
        env = rt.readonly.read_roadbook(name=name, tier=tier)
        return _envelope_to_mcp_content(rt, env, include_image=False)

    @server.tool(structured_output=False)
    def write_roadbook(
        name: str,
        content: str,
        tier: Literal["local", "pending"] = "local",
    ) -> list[mcp_types.TextContent]:
        """创建或更新本地/待审核 App 路书（单文件胖目录树 Markdown；shipped 内置目录只读不可写）。"""
        env = rt.readonly.write_roadbook(name=name, content=content, tier=tier)
        return _envelope_to_mcp_content(rt, env, include_image=False)

    @server.tool(structured_output=False)
    def note(
        action: Literal["read", "append", "set_goal", "set_plan", "clear"] = "read",
        content: str | None = None,
        items: list[str] | None = None,
    ) -> list[mcp_types.TextContent]:
        """轻量可选任务便签与交接黑板（TaskState）。"""
        env = rt.readonly.note(action=action, content=content, items=items)
        return _envelope_to_mcp_content(rt, env, include_image=False)

    @server.tool(structured_output=False)
    def subtask_control(
        action: Literal["start", "report", "takeover", "resume", "finish", "status", "inspect_step"] = "status",
        goal: str = "",
        checkpoint_every: int = 9,
        unchanged_limit: int = 2,
        loop_window: int = 12,
        loop_repeat: int = 3,
        max_handoffs: int = 3,
        summary: str = "",
        answer: str | None = None,
        handover_note: str = "",
        step_no: int | None = None,
        include_image: bool = True,
        marked: bool = True,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """L3 主模型 ↔ L2 子智能体（`toco-operator`）协同看门狗与巡检闸门（SQLite WAL 跨进程同步）：
        - `start`（L3 派工前调用）：开启子任务监控、设置每 `checkpoint_every`（默认 9）步定时巡检挂起与 0-Token 异常看门狗；
        - `report`（L2 准备交卷前调用）：挂起并自动生成增量紧凑拼图（最多 9 宫格，图上仅标红点/箭头、文字附 `collage_map` 各格 `media_id`）与 StepLedger 供 L3 验收；
        - `takeover`（仅 L3 调用）：解锁切入 L3 接管模式，默认一并返回当前最新单张高清原图供精准点击定位；
        - `resume`（仅 L3 调用）：解锁 L2 并开启下一段巡检窗口（可附 `handover_note`），随后用 `send_message` 唤醒同一子智能体继续；
        - `finish`（仅 L3 调用）：关闭子任务回到透明直控 IDLE 态；
        - `status`：查看当前状态、StepLedger 与增量拼图/各格 `media_id` 清单；
        - `inspect_step`（仅 L3 按需钻取）：按 `step_no` 调取单步完整意图/思考与无损高清原图/红点图。
        """
        if action == "start":
            data = rt.supervisor.start(
                goal=goal,
                checkpoint_every=checkpoint_every,
                unchanged_limit=unchanged_limit,
                loop_window=loop_window,
                loop_repeat=loop_repeat,
                max_handoffs=max_handoffs,
            )
            env = ResultEnvelope(
                ok=True,
                status="ok",
                run_id=rt.recorder.current_parent_id,
                tool="subtask_control",
                summary=f"已开启协同子任务监控（checkpoint_every={data['checkpoint_every']}，unchanged_limit={data['unchanged_limit']}）。",
                data=data,
            )
            return _envelope_to_mcp_content(rt, env, include_image=False)

        if action == "report":
            last_snap = rt._get_last_snapshot()
            pkt = rt.supervisor.report(
                summary=summary,
                answer=answer,
                latest_media_id=last_snap.media_id if last_snap else None,
            )
            env = ResultEnvelope(
                ok=True,
                status="checkpoint",
                run_id=rt.recorder.current_parent_id,
                tool="subtask_control",
                summary="已生成 L3 终局验收包并软锁写工具；请立即把 data.supervision 回执发给上级 L3 验收。",
                data={"supervision": pkt},
                screenshot_id=pkt.get("collage_media_id"),
            )
            return _envelope_to_mcp_content(rt, env, include_image=False)

        if action == "takeover":
            data = rt.supervisor.takeover(reason=handover_note or summary)
            latest_mid = data.get("latest_media_id")
            if not latest_mid:
                last_snap = rt._get_last_snapshot()
                latest_mid = last_snap.media_id if last_snap else None
                if latest_mid:
                    data["latest_media_id"] = latest_mid
            env = ResultEnvelope(
                ok=True,
                status="ok",
                run_id=rt.recorder.current_parent_id,
                tool="subtask_control",
                summary=data["message"],
                data=data,
                screenshot_id=latest_mid,
            )
            return _envelope_to_mcp_content(
                rt,
                env,
                include_image=bool(include_image and latest_mid),
                preserve_full_resolution=True,
            )

        if action == "resume":
            data = rt.supervisor.resume(
                checkpoint_every=checkpoint_every if checkpoint_every > 0 else None,
                handover_note=handover_note,
            )
            env = ResultEnvelope(
                ok=True,
                status="ok",
                run_id=rt.recorder.current_parent_id,
                tool="subtask_control",
                summary=data["message"],
                data=data,
            )
            return _envelope_to_mcp_content(rt, env, include_image=False)

        if action == "finish":
            data = rt.supervisor.finish(summary=summary)
            env = ResultEnvelope(
                ok=True,
                status="ok",
                run_id=rt.recorder.current_parent_id,
                tool="subtask_control",
                summary=f"子任务已结束并恢复 IDLE 直控态（总步数 {data['total_steps']}）。",
                data=data,
            )
            return _envelope_to_mcp_content(rt, env, include_image=False)

        if action == "inspect_step":
            if step_no is None:
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=rt.recorder.current_parent_id,
                    tool="subtask_control",
                    error_code="VALIDATION_ERROR",
                    summary="inspect_step 需要指定 step_no（1-based 步号）。",
                )
                return _envelope_to_mcp_content(rt, env, include_image=False)
            rec = rt.supervisor.get_step_detail(int(step_no))
            if rec is None:
                env = ResultEnvelope(
                    ok=False,
                    status="not_found",
                    run_id=rt.recorder.current_parent_id,
                    tool="subtask_control",
                    summary=f"未找到第 {step_no} 步记录。",
                )
                return _envelope_to_mcp_content(rt, env, include_image=False)
            chosen_mid = (
                (rec.marked_media_id or rec.before_media_id or rec.after_media_id)
                if marked
                else (rec.after_media_id or rec.before_media_id)
            )
            env = ResultEnvelope(
                ok=True,
                status="ok",
                run_id=rec.run_id or rt.recorder.current_parent_id,
                tool="subtask_control",
                summary=f"S{rec.step:02d}[{rec.actor}] {rec.tool}({rec.args_brief}) d={rec.changed_ratio*100:.1f}%",
                data={"step_record": rec.to_dict()},
                screenshot_id=chosen_mid,
            )
            return _envelope_to_mcp_content(
                rt,
                env,
                include_image=bool(include_image and chosen_mid),
                preserve_full_resolution=True,
            )

        data = rt.supervisor.get_status()
        env = ResultEnvelope(
            ok=True,
            status="ok",
            run_id=rt.recorder.current_parent_id,
            tool="subtask_control",
            summary=f"子任务状态：{data['status']}（总步数 {data['total_steps']}，距巡检 {data['steps_since_checkpoint']}/{data['checkpoint_every']}）。",
            data=data,
        )
        return _envelope_to_mcp_content(rt, env, include_image=False)

    return server


def main() -> None:
    server = build_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
