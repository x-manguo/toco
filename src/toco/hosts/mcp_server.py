"""Shell A Stdio MCP Server exposing Toco tools with structured JSON + ImageContent."""
from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any, Literal

from mcp import types as mcp_types
from mcp.server.mcpserver import MCPServer

from toco.config import TocoSettings
from toco.core.types import A3Spec, Locator, ResultEnvelope, TocoValidationError
from toco.runtime.controller import TocoRuntime
from toco.tools.transcript_brief import (
    DEFAULT_BRAIN_ROOT,
    estimate_tokens,
    parse_transcript_brief,
    render_markdown,
    resolve_transcript_path,
)


_PURE_TOUCH_SYSTEM_KEYS: frozenset[str] = frozenset(
    {"back", "home", "recent", "volume_up", "volume_down"}
)


def _safe_media_path(rt: TocoRuntime, media_id: str | None) -> str | None:
    if not media_id:
        return None
    try:
        return str(rt.media.get_path(str(media_id)))
    except Exception:
        return None


def _is_supervised_worker(rt: TocoRuntime) -> bool:
    if not rt.supervisor.is_active():
        return False
    st = rt.supervisor.load_state()
    return st.status != "supervisor_takeover"


def _build_locator(
    *,
    kind: Literal["auto", "vision", "coord", "ocr"] = "auto",
    visual_appearance: str | None = None,
    relative_anchor: str | None = None,
    click_target_hint: str | None = None,
    instruction: str | None = None,
    x: float | None = None,
    y: float | None = None,
    coord_frame: str | None = None,
    ocr_text: str | None = None,
) -> Locator:
    effective_kind: Literal["vision", "coord", "ocr"]
    if kind == "auto":
        if x is not None and y is not None:
            effective_kind = "coord"
        elif ocr_text and str(ocr_text).strip():
            # Prefer zero-cost local OCR first; if visual fallback fields are also present,
            # LocatorRegistry seamlessly falls back to vision when OCR misses or is ambiguous.
            effective_kind = "ocr"
        else:
            effective_kind = "vision"
    elif (
        kind == "vision"
        and x is not None
        and y is not None
        and not visual_appearance
        and not relative_anchor
        and not instruction
        and not (ocr_text and str(ocr_text).strip())
    ):
        effective_kind = "coord"
    else:
        effective_kind = kind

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
    force_inline_image: bool = False,
) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
    payload = env.model_dump(exclude_none=True)
    if strip_raw_pixels:
        payload = _strip_pixel_fields(payload)
    image_item: mcp_types.ImageContent | None = None
    allow_inline = bool(force_inline_image or getattr(runtime.settings, "mcp_inline_image", True))
    if include_image and allow_inline and env.screenshot_id:
        try:
            b64, mime = runtime.media.encode_for_mcp(
                env.screenshot_id,
                max_edge=0 if preserve_full_resolution else runtime.settings.mcp_image_max_edge,
                fmt="png" if preserve_full_resolution else runtime.settings.mcp_image_format,
                jpeg_quality=runtime.settings.mcp_jpeg_quality,
                max_bytes=0 if preserve_full_resolution else runtime.settings.mcp_image_max_bytes,
            )
            image_item = mcp_types.ImageContent(type="image", data=b64, mimeType=mime)
        except Exception as exc:
            payload["image_encode_warning"] = f"Failed to inline screenshot {env.screenshot_id}: {exc}"
    items: list[mcp_types.TextContent | mcp_types.ImageContent] = [
        mcp_types.TextContent(
            type="text",
            text=json.dumps(payload, ensure_ascii=False, indent=2),
        )
    ]
    if image_item is not None:
        items.append(image_item)
    return items


def _supervision_locked_envelope(rt: TocoRuntime, tool_name: str, lock_pkt: dict[str, Any]) -> ResultEnvelope:
    return ResultEnvelope(
        ok=False,
        status="blocked",
        run_id=rt.recorder.current_parent_id,
        tool=tool_name,
        error_code="SUBTASK_LOCKED",
        summary=(
            f"子任务已处于 {lock_pkt.get('status')} 软锁状态（trigger={lock_pkt.get('trigger')}），已拦截本次操作。"
            "【硬性停手】禁止再调用任何手机或工具（run_script / tap / observe 等），"
            "请立即仅调用 send_message 把 data.supervision 回执原样发给上级 L3（严禁自行解锁）。"
        ),
        data={"supervision": lock_pkt},
    )


def _check_l3_only_allowed(
    rt: TocoRuntime,
    tool_name: str,
    supervisor_token: str | None,
) -> ResultEnvelope | None:
    """Backend hard-block preventing L2 workers from calling L3-only tools during an active subtask."""
    if not rt.supervisor.is_active():
        return None
    st = rt.supervisor.load_state()
    if st.status in ("idle", "supervisor_takeover"):
        return None
    if rt.supervisor.verify_token(supervisor_token):
        return None
    return ResultEnvelope(
        ok=False,
        status="blocked",
        run_id=rt.recorder.current_parent_id,
        tool=tool_name,
        error_code="L3_ONLY_FORBIDDEN",
        summary=(
            f"工具 `{tool_name}` 仅限 L3 主控调用（当前子任务状态={st.status}）。"
            "L2 子智能体无权写入路书/用户经验或调阅轨迹简报，请将发现口头回报给 L3 审核处理；"
            "若你是 L3 主控且尚未 takeover/finish，请传入 `subtask_control('start')` 返回的 `supervisor_token`。"
        ),
        data={"subtask_status": st.status, "tool": tool_name},
    )


def _record_supervised_step(
    rt: TocoRuntime,
    env: ResultEnvelope,
    *,
    tool_name: str,
    args_brief: str,
    intent: str | None = None,
) -> ResultEnvelope:
    if not rt.supervisor.is_active():
        return env
    if not env.ok:
        err_sup = rt.supervisor.record_error(
            tool=tool_name,
            reason=str(env.error_code or env.status or "error"),
            detail=env.summary or "",
        )
        if err_sup.get("active"):
            env.data["supervision"] = err_sup
            if err_sup.get("triggered"):
                env.status = "escalate"
                pkt = err_sup.get("packet") or {}
                env.summary = (
                    f"{env.summary} | [ESCALATE] 连续失败已触发挂起（{pkt.get('trigger')}），写工具已软锁。"
                    "【硬性停手】禁止再调用任何手机工具（run_script / tap / observe 等），请立即仅调用 send_message 将 data.supervision.packet 原样回报给上级 L3。"
                )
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
                f"{env.summary} | [{kind.upper()}] 已触发挂起（{pkt.get('trigger')}），写工具已软锁。"
                "【硬性停手】禁止再调用任何手机工具（run_script / tap / observe 等），请立即仅调用 send_message 将 data.supervision.packet 原样回报给上级 L3。"
            )
    return env


def build_mcp_server(runtime: TocoRuntime | None = None) -> MCPServer:
    """Construct the Toco MCPServer wired to a TocoRuntime instance."""
    if runtime is None:
        # Long-lived stdio MCP server serves many consecutive tasks; disable the per-session
        # hard step cap by default unless explicitly configured via TOCO_MAX_SESSION_STEPS.
        def _env_int(name: str, default: int) -> int:
            raw = os.environ.get(name, "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                return default

        def _env_float(name: str, default: float) -> float:
            raw = os.environ.get(name, "").strip()
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError:
                return default

        mcp_settings = TocoSettings(
            max_session_steps=_env_int("TOCO_MAX_SESSION_STEPS", 0),
            max_session_cost_usd=_env_float("TOCO_MAX_SESSION_COST_USD", 5.0),
        )
        rt = TocoRuntime(mcp_settings, session_title="toco_mcp_session")
    else:
        rt = runtime
    server = MCPServer(
        name="toco-mobile",
        instructions=(
            "Toco Lab Android GUI Agent MCP Server (24 pure-touch tools). "
            "All coordinates, boxes, and distances use unified [0..1000] x [0..1000] normalized space "
            "(top-left [0,0], bottom-right [1000,1000]; never assume or convert raw device pixels). "
            "Single-step tools NEVER silently dismiss popups; judge popups from screenshots. "
            "Multi-step deterministic workflows run inside `run_script` (read `run_script.json` for the complete sandbox primitive signatures, return schemas, guards, and mounted `macros.*`). "
            "Use `inspect_run(run_id, mode='children'|'detail')` and `view_image(media_id)` for progressive log forensics."
        ),
    )

    @server.tool(structured_output=False)
    def doctor(probe_gemini: bool = False) -> list[mcp_types.TextContent]:
        """检查手机连接（ADB/采集卡）、屏幕锁、剪贴板桥接、决策模型 API、本地 OCR 引擎与数据库状态。"""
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
        kind: Literal["auto", "vision", "coord", "ocr"] = "auto",
        ocr_text: str | None = None,
        count: int = 1,
        interval_ms: int = 80,
        verify_target: bool = False,
        wait_after_s: float = 0.45,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """定位并点击控件，返回点击后的最新截图。
        - 传 `ocr_text` 走本地 0 元精确 OCR 定位（同时附带 `visual_appearance` + `relative_anchor` 时，OCR 漏检或重名自动无缝回退给决策模型视觉定位）。
        - `count=1` 单击、`count=2` 双击、`count=N` 按 `interval_ms` 连续点击 N 次（如连点软键盘退格键精确删 N 字，或连点 `+`/`-` 按钮）。
        - 传 `(x, y)` 适用于已亲眼看过的当前截图，或配合 `coord_frame`（由 `crop_zoom` 返回的 `screenshot_id`）直接报局部放大图内的 `[0..1000]` 坐标自动还原为全屏落点。
        - 可选 `verify_target=True` 在真正点击前打洋红十字准星让决策模型（Decision）复核落点。
        """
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
            eff_count = max(1, int(count))
            env = rt.actions.tap(
                loc,
                count=eff_count,
                interval_ms=interval_ms,
                wait_after_s=wait_after_s,
                verify_target=verify_target,
            )
            brief = f"{x},{y}" if (x is not None and y is not None) else (ocr_text or visual_appearance or instruction or "")[:40]
            if eff_count > 1:
                brief = f"{brief} x{eff_count}"
            env = _record_supervised_step(rt, env, tool_name="tap", args_brief=brief)
        except TocoValidationError as exc:
            env = ResultEnvelope(
                ok=False,
                status="error",
                run_id=rt.recorder.current_parent_id,
                tool="tap",
                error_code=exc.error_code,
                summary=str(exc),
            )
            env = _record_supervised_step(rt, env, tool_name="tap", args_brief="validation_error")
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
        kind: Literal["auto", "vision", "coord", "ocr"] = "auto",
        ocr_text: str | None = None,
        duration_ms: int = 800,
        wait_after_s: float = 0.45,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """定位并长按控件（按住 `duration_ms` 毫秒后抬起），返回操作后最新截图。支持 `ocr_text` 优先本地 OCR（附带视觉描述可自动回退）。常用于呼出上下文菜单或长按软键盘退格键连续删光旧文本。传 `(x, y)` 适用于已看过截图，并支持 `coord_frame` 报放大图局部坐标。"""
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
                ocr_text=ocr_text,
            )
            env = rt.actions.long_press(loc, duration_ms=duration_ms, wait_after_s=wait_after_s)
            brief = f"{x},{y}" if (x is not None and y is not None) else (ocr_text or visual_appearance or instruction or "")[:40]
            env = _record_supervised_step(rt, env, tool_name="long_press", args_brief=brief)
        except TocoValidationError as exc:
            env = ResultEnvelope(
                ok=False,
                status="error",
                run_id=rt.recorder.current_parent_id,
                tool="long_press",
                error_code=exc.error_code,
                summary=str(exc),
            )
            env = _record_supervised_step(rt, env, tool_name="long_press", args_brief="validation_error")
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
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """滑动屏幕：可传方向 direction ('up'/'down'/'left'/'right') 或传归一化起止坐标 [0..1000]。注意 direction 表示手指移动方向而非页面滚动方向——例如向下浏览下方更多内容请传 direction='up'（手指从下往上推），回到顶部请传 direction='down'（手指从上往下拉）。列表浏览保持默认 duration_ms=350（刹车式慢滑零过冲）；拉应用抽屉/下拉通知栏等系统手势建议传 duration_ms=160（快滑一拉到位）。"""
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
        env = _record_supervised_step(rt, env, tool_name="swipe", args_brief=str(brief))
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def type_text(
        text: str,
        visual_appearance: str | None = None,
        relative_anchor: str | None = None,
        click_target_hint: str | None = None,
        instruction: str | None = None,
        x: float | None = None,
        y: float | None = None,
        coord_frame: str | None = None,
        hide_keyboard: bool = False,
        wait_after_s: float = 0.35,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """纯触控文本输入：通过局域网写入手机剪贴板 → 等待软键盘顶部建议条刷新 → 由决策模型精准点击建议胶囊上屏（支持中文/emoji/多行/URL；可选传定位参数先点选输入框唤起软键盘）。
        本工具只负责把 `text` 粘贴上屏，不隐式清空旧文本也不隐式提交回车：
        - 清空旧内容：点输入框内 `×` 清除图标，或 `long_press` 软键盘退格键（删 N 字可用 `tap(..., count=N)` 连点退格键）；
        - 提交搜索/确认：显式点击页面搜索按钮或软键盘右下角搜索/确认键；
        - 软键盘展开时屏幕上半部仍可直接点击/滑动，仅当底部目标被遮挡时传 `hide_keyboard=True`。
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
                env = _record_supervised_step(rt, env, tool_name="type_text", args_brief="validation_error")
                return _envelope_to_mcp_content(rt, env, include_image=False)
        env = rt.actions.type_text(
            text,
            method="gboard_chip",
            locator=loc,
            clear_first=False,
            press_enter=False,
            hide_keyboard=hide_keyboard,
            wait_after_s=wait_after_s,
        )
        env = _record_supervised_step(rt, env, tool_name="type_text", args_brief=repr(text[:36]))
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def press_key(
        key: str,
        wait_after_s: float = 0.35,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """发送手机系统导航/物理按键：仅用于 `back` / `home` / `recent` / `volume_up` / `volume_down`（勿用于输入法回车或退格；提交与删字请直接触控页面或软键盘按键）。"""
        lock_pkt = rt.supervisor.check_write_allowed()
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "press_key", lock_pkt), include_image=False)
        klow = str(key or "").strip().lower()
        if klow not in _PURE_TOUCH_SYSTEM_KEYS:
            env = ResultEnvelope(
                ok=False,
                status="error",
                run_id=rt.recorder.current_parent_id,
                tool="press_key",
                error_code="forbidden_non_system_key",
                summary=(
                    f"纯触控模式禁止 press_key({key!r})；仅允许系统导航/物理键 "
                    "back / home / recent / volume_up / volume_down（提交与删字请直接触控页面或软键盘按键）。"
                ),
            )
            env = _record_supervised_step(rt, env, tool_name="press_key", args_brief=klow)
            return _envelope_to_mcp_content(rt, env, include_image=False)
        env = rt.actions.press_key(klow, wait_after_s=wait_after_s)
        env = _record_supervised_step(rt, env, tool_name="press_key", args_brief=klow)
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def wait(seconds: float = 1.0) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """等待页面加载或动画结束，并返回刷新后的最新截图。"""
        lock_pkt = rt.supervisor.check_write_allowed()
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "wait", lock_pkt), include_image=False)
        env = rt.actions.wait(seconds=seconds)
        env = _record_supervised_step(rt, env, tool_name="wait", args_brief=f"{seconds}s")
        return _envelope_to_mcp_content(rt, env)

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
        kind: Literal["auto", "vision", "coord", "ocr"] = "auto",
        ocr_text: str | None = None,
        hold_wait_s: float = 0.55,
        ttl_ms: int = 60000,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """流式触控 [1/3 按住]：按下并保持按住目标（不抬起），返回 `touch_id` 与按住后的实时截图（自带 TTL 自动抬起防卡死）。须与 `touch_move` / `move_until`（移动或视觉闭环）及 `touch_up`（松手）配合使用；支持 `ocr_text` 与 `coord_frame`。"""
        lock_pkt = rt.supervisor.check_write_allowed()
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "touch_down", lock_pkt), include_image=False)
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
            env = rt.actions.touch_down(loc, hold_wait_s=hold_wait_s, ttl_ms=ttl_ms)
            brief = f"{x},{y}" if (x is not None and y is not None) else (ocr_text or visual_appearance or instruction or "")[:40]
            env = _record_supervised_step(rt, env, tool_name="touch_down", args_brief=brief)
        except TocoValidationError as exc:
            env = ResultEnvelope(
                ok=False,
                status="error",
                run_id=rt.recorder.current_parent_id,
                tool="touch_down",
                error_code=exc.error_code,
                summary=str(exc),
            )
            env = _record_supervised_step(rt, env, tool_name="touch_down", args_brief="validation_error")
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
        """流式触控 [2/3 移动]：配合 `touch_down` 返回的 `touch_id`，在不抬起手指的前提下移动，最后调用 `touch_up` 松手。支持 4 种自然寻址（统一 `[0..1000]` 归一化坐标，每步立即返回截图）：
        1. 多拐点路径：`waypoints=[[x1,y1], ...]`（可尾部附带 A3 终点定位）。
        2. 8 方向步进：`direction` (`up/up_right/right/down_right/down/down_left/left/up_left`) + `distance_norm`（按屏幕短边=1000 等距换算，横竖斜 8 方向物理步长一致，默认 80）。
        3. 朝参考目标推进指定步长：`toward_norm=[x,y]`（或 A3 + `distance_norm`）沿连线前进一段而不一步冲过头。
        4. 直达定位点或相对微调：`visual_appearance`+`relative_anchor` / `(x,y)`（可配 `coord_frame` 放大图局部坐标） / `(dx_norm, dy_norm)`。
        """
        lock_pkt = rt.supervisor.check_write_allowed()
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "touch_move", lock_pkt), include_image=False)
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
                env = _record_supervised_step(rt, env, tool_name="touch_move", args_brief="validation_error")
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
        brief = direction or (f"{x},{y}" if (x is not None and y is not None) else (visual_appearance or instruction or "move"))
        env = _record_supervised_step(rt, env, tool_name="touch_move", args_brief=str(brief)[:40])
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
        """流式触控 [2/3 视觉闭环]：配合 `touch_down` 返回的 `touch_id`，由上层编写给决策模型（Decision）的视觉判定条件自动迭代微调（传 `release=False` 可停稳复核截图后再调 `touch_up` 松手），支持 3 种模式：
        - **1D 连续精密校准**（`axis='horizontal'|'vertical'`, `advance_direction='auto'`）：手写 `under_condition` / `aligned_condition` / `over_condition`，自动试探辨向 + 二分夹逼。
        - **2D 自由平面贴靠**（`axis='free'`）：定位目标 + 平滑滑入 + 局部高清复核 `aligned_condition`。
        - **2D 8方向 × 3档步长实时导航**（`axis='steer'`）：画面自动叠加当前手指标记与已走轨迹，每步由决策模型决定 8 方向（或 `arrived`/`blocked`）与 `large/medium/small` 步长（可自定义归一化 `step_sizes_norm`，默认 `{"large": 222, "medium": 120, "small": 48}`），配合 `steer_hint` 与 `aligned_condition` 实现动态微调。
        """
        lock_pkt = rt.supervisor.check_write_allowed()
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "move_until", lock_pkt), include_image=False)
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
                env = _record_supervised_step(rt, env, tool_name="move_until", args_brief="validation_error")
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
        env = _record_supervised_step(rt, env, tool_name="move_until", args_brief=f"{axis}:{goal[:30]}")
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def run_script(
        code: str,
        summary: str = "",
        profile: Literal["full", "operator"] = "full",
        app: str | None = None,
        max_actions: int | None = None,
        include_screenshot: bool = True,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """受限 Python 沙盒多步编排引擎：在无宿主机权限的隔离进程中执行顶层 Python 剧本，通过受控 RPC 驱动纯触控操作、本地 OCR 与决策模型（Decision）。

        【重要语法与回传契约】
        - 剧本为顶层脚本，不可写顶层 `return`；回传数据用 `emit(data)`（实时落盘，中途暂停/异常不丢）或赋值 `result = ...`（末行独立数据表达式也会自动捕获至 `result`）。
        - 仅允许 `except ActionError:` 或具体 Python 异常做局部容错，禁止裸 `except:`（避免误吞安全红线与预算停机信号）。
        - 沙盒预注入标准库：`re`, `json`, `math`, `datetime`, `statistics`, `collections`, `time`（仅安全版 `sleep`/`time`/`monotonic`）；可 `import`：`itertools`, `functools`, `decimal`, `fractions`, `random`, `heapq`, `bisect`, `string`, `calendar`, `colorsys`, `unicodedata`, `difflib`, `textwrap`, `hashlib`；`profile="full"` 额外开放 `PIL` 与 `numpy`。禁用 `os`/`sys`/`subprocess`/`open`/网络/`eval`。
        - 返回 `data` 核心字段：`status`（`"ok"|"budget_paused"|"escalated"|"error"`）、`result`、`emitted`（所有 `emit` 列表）、`snapshots`（`{tag: {"media_id", "path"}}`，含 `snapshot`/`longshot`/筛选拼图，可直接 `read_file(path)`）、`latest_screenshot_path`、`foreground_package`、`foreground_activity`、`actions_done`、`recent_steps`。

        【档位与预算】
        - `profile="full"`（L3 主控）：默认上限 `max_actions=100`（可调至 300）、80 次决策、300s；允许对已看过截图或运行时 `item.xy` 传 `[0..1000]` 归一化 `xy`。
        - `profile="operator"`（L2 监管期后端硬锁）：允许对已看过截图直报 `[0..1000]` 归一化 `xy`（或运行时 `item.xy`）、无 `PIL`/`numpy`，上限 10 步优雅暂停（`budget_paused`）并计入 StepLedger。

        【默认常驻免费搭便车守卫 & `guard()`】
        - 每次视觉决策自动搭便车监测：`popup_ad="close"`（广告弹窗自动关闭并原地重试）、`popup_benefit="escalate"`（真实领券福利交权）、`error_page="retry"`（加载/断网异常页自动重试 1 次仍异常交权）、安全红线 `safety`（登录/验证码/支付/风控及前台跃迁至敏感 Activity，恒为刹车交权不可弱化）。
        - 仅需临时覆写策略或挂额外监听时使用：
          `with guard(popup_ad="close"|"escalate"|"ignore", popup_benefit="escalate"|"close"|"ignore", error_page="retry"|"escalate"|"ignore", watch="<视觉触发条件>"):`

        【4 组预注入原语（全部无需 import）】

        1. 摸手机（纯触控，松手即止；坐标统一 `[0..1000]`）
        - `tap(exact_text=None, intent=None, xy=None, require=None, count=1, interval_ms=80, wait="navigate") -> None`
          定位路由：`exact_text` 走 0 元本地 OCR（兼容剥离 1~2 位图标伪前缀）；同时传 `intent` 时 OCR 漏检或重名自动回退给决策模型；`xy` 支持归一化 `[x, y]` 或直接传 `item` / `item.xy`（也可 `tap(item)`）；`require` 为点击前视觉硬校验条件；`count=2..20` 用于双击或连点（如连点退格键删 N 字）。
        - `double_tap(exact_text=None, intent=None, xy=None, require=None, wait="instant") -> None`
        - `long_press(exact_text=None, intent=None, xy=None, require=None, duration_ms=800, wait="navigate") -> None`（如长按退格键连续清空、呼出长按菜单）
        - `swipe(direction=None, start=None, end=None, speed="normal", wait="instant") -> SwipeResult`
          `direction`: `"up"|"down"|"left"|"right"`（`up`=手指上滑看下方更多）；`start`/`end` 为可选 `[x, y]`；`speed`: `"normal"|"fast"|"slow_stitch"`（须关键字传参）。
          返回 `SwipeResult`：`.changed: bool`（可用于触底判断，对象本身支持真值判断 `if not swipe(...):`）、`.changed_ratio: float`、`.media_id: str | None`。
        - `drag(start, end, hold_ms=0, duration_ms=450, wait="instant") -> None`（`start`/`end` 支持 `[x, y]` 或 `item`）
        - `pinch(action="zoom_in"|"zoom_out", center=None, scale=1.0, wait="instant") -> None`（仅硬件 HID 支持）
        - `type_text(text, xy=None, exact_text=None, intent=None, wait="instant") -> None`
          纯触控上屏：写剪贴板后点击软键盘顶部建议胶囊（不隐式清空旧文本，不隐式按回车）。若输入框已聚焦且键盘已展开，请直接 `type_text(text)` **勿传定位参数**；确需先点输入框时，`intent` 只描述输入框控件，勿含「粘贴/剪贴板」字样。
        - `press_key(name, wait="instant") -> None`（仅系统物理/导航键：`"BACK"|"HOME"|"RECENT"|"VOLUME_UP"|"VOLUME_DOWN"`；`BACK`/`HOME` 默认自动做轻量快稳态收口）
        - `wait(preset="instant") -> None`（预设 `"instant"|"navigate"|"load"|"launch"`，或直接传秒数；`macros.open_app` / `tap(wait="load")` / `swipe` 均已内置等待，无需再叠加多余 `wait(...)`）

        2. 看屏幕与流程控制
        - `see(condition=None, exact_text=None) -> bool`：判断当前屏幕是否满足文本（0 元 OCR）或视觉语义条件（决策模型，灰区自动升清复核）。
        - `assert_see(condition=None, exact_text=None) -> None`：不满足立即刹车交权。
        - `wait_until(condition=None, exact_text=None, max_s=8.0) -> None`：轮询至满足，超时刹车交权。
        - `foreground_app() -> dict`：0ms / 0 元查询前台，返回 `{"package": str, "activity": str}`。
        - `escalate(reason="script_escalated") -> None`：主动刹车并交回当前现场图与进度。

        3. 留画面（显式相机与长截屏）
        - `snapshot(tag="snap") -> FrameHandle`：抓取当前高清帧并写入 `data.snapshots[tag]`。
          `FrameHandle` 属性/方法：`.media_id: str`, `.width: int`, `.height: int`, `.tag: str`；`full` 档位额外支持 `.pil() -> PIL.Image`、`.numpy() -> ndarray`。
        - `with longshot(name="long") as shot:`（或 `rec = longshot_start(name)` / `longshot_end(rec)`）：进块拍第 0 帧，块内 `swipe` 建议统一使用 `speed="slow_stitch"` 自动采帧，出块无损竖拼并自动写入 `data.snapshots["longshot_<name>"]`。
          `LongshotProxy` 属性：`.image -> FrameHandle`（拼接长图）、`.frames -> list[FrameHandle]`（原始切片列表）；**无 `.path` 属性**。`ocr_text(shot)` / `distill(shot, ...)` 会自动按原始逐帧识别防超长图失真。

        4. 离线算力、决策原语与透明宏
        - `ocr_text(images) -> list[str]`：本地 0 元 OCR 抽去重段落；`images` 支持单个 `FrameHandle`、`LongshotProxy` 或其列表；低置信度段落带 `[low_conf]` 标注。
        - `extract_items(frame=None, dedup=None, skip_bottom_clipped=True) -> list[ItemProxy]` + `ItemDeduper(y_tol_px=135.0)`：
          结合本地 OCR 与决策模型将列表/瀑布流切分成结构化卡片条目（传 `dedup` 可跨翻页去重）。
          每项 `ItemProxy` 同时支持属性和字典读取：`.text: str`（`" | "` 拼接文本）、`.xy: [x, y]`（带来源帧防过期校验）、`.bbox: [x0, y0, x1, y1]`、`.id: int`、`.n_blocks: int`、`.edge_clipped: "top"|"bottom"|None`。
        - `decision_filter(items, criteria) -> list`：纯文本决策模型 1-Shot 批量筛选任意列表（`ItemProxy`/`dict`/`str`），保持原类型与原顺序返回命中子集（容忍 OCR 错字，自动按 80 条分批）。
        - `decision_pick_images(frames, criteria, max_images=None, collage=True, tag=None) -> dict`：
          决策模型并行逐帧评估 `frames`（`FrameHandle` 列表或 `shot.frames`），挑出含满足 `criteria` 关键信息的帧；命中 >1 张且 `collage=True` 时自动按最多 3×3 九宫格拼图并注册至 `data.snapshots`（未生成拼图时单帧亦自动注册至 `data.snapshots`；多次调用自动编号防覆盖，可用 `tag` 自定义前缀）。
          返回：`{"picked_indices": list[int], "picked_frames": list[FrameHandle], "collages": list[FrameHandle]}`（每个 `FrameHandle.tag` 即对应的 `data.snapshots` 键名）。
        - `decision_ask(question, frame=None, text_context=None) -> bool`：
          向决策模型提单个是非判断问题（灰区自动升清复核）。可传指定 `frame`、纯文本 `text_context` 或两者兼传；两者均省略时默认抓取当前屏幕。
        - `decision_choose(question, choices, frame=None, text_context=None) -> str | None`：
          向决策模型做单选。`choices` 支持 `list[str]` 或 `{选项键: 选项说明}` 字典，返回命中选项键（无法判断返回 `None`）；`frame`/`text_context` 规则同 `decision_ask`。
        - `distill(inputs, topic, max_images=3, *, pick_images=False) -> dict`：
          多态原文提纯，自动兼容 `FrameHandle`/`LongshotProxy`/`str` 及其列表（图片先本地 OCR，再由决策模型筛出与 `topic` 相关的原文段落；默认只提纯文字，传 `pick_images=True` 时额外挑最多 `max_images` 张关键图并拼九宫格注册至 `data.snapshots`）。
          返回：`{"topic": str, "useful_paragraphs": list[str], "kept_paragraph_count": int, "raw_paragraph_count": int, "picked_media_ids": list[str], "collage_media_ids": list[str], "snapshot_tags"?: list[str], "note"?: str}`。
        - `emit(data) -> None`：实时追加一条结构化数据到 `data.emitted`。
        - 透明玻璃盒宏（`macros.*`，全局自动挂载无需 `import`）：
          - 设备级宏：`macros.open_app(app_name, max_swipes=4, package=None)`、`macros.back_until(target_page_desc, max_backs=4, on_miss="escalate"|"return_false", exact_text=None)`。
          - App 专属宏：所有已建档路书的 `macros.py` 自动挂载为 `macros.<alias>.*`（通过 `query_roadbook(app=...)` 查阅可用函数名、参数与源码）。
        """
        sup_state = rt.supervisor.load_state() if rt.supervisor.is_active() else None
        is_supervised_worker = bool(sup_state is not None and sup_state.status != "supervisor_takeover")
        lock_pkt = rt.supervisor.check_write_allowed() if is_supervised_worker else None
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "run_script", lock_pkt), include_image=False)

        # Hard backend enforcement: during L2 worker supervision, ALWAYS lock profile="operator" and cap max_actions<=10
        eff_profile: Literal["full", "operator"] = "operator" if is_supervised_worker else profile
        eff_max_actions = (
            min(10, max(1, int(max_actions))) if (is_supervised_worker and max_actions is not None) else max_actions
        )

        prev_hook = rt.script_runner.on_action_hook
        l2_triggered_sup: list[dict[str, Any]] = []
        if is_supervised_worker:
            def _l2_hook(
                act_name: str,
                mid: str | None,
                label: str,
                *,
                before_media_id: str | None = None,
                before_img: Any = None,
                point_norm: list[float] | None = None,
                start_norm: list[float] | None = None,
                end_norm: list[float] | None = None,
            ) -> dict[str, Any] | None:
                after_im = None
                if mid:
                    try:
                        after_im = rt.media.load_image(str(mid))
                    except Exception:
                        after_im = None
                bef_im = before_img
                if bef_im is None and before_media_id:
                    try:
                        bef_im = rt.media.load_image(str(before_media_id))
                    except Exception:
                        bef_im = None
                sup_res = rt.supervisor.record_step(
                    tool=act_name,
                    args_brief=label,
                    intent=label,
                    before_img=bef_im,
                    after_img=after_im,
                    before_media_id=before_media_id,
                    after_media_id=mid,
                    point_norm=point_norm,
                    start_norm=start_norm,
                    end_norm=end_norm,
                    reset_errors=False,
                )
                if sup_res and sup_res.get("triggered"):
                    l2_triggered_sup.append(sup_res)
                    inner = sup_res.get("packet") or {}
                    trig = str(inner.get("trigger") or "supervision_checkpoint")
                    hk_kind = str(sup_res.get("kind") or "checkpoint")
                    return {
                        "locked": True,
                        "kind": hk_kind,
                        "reason": trig,
                        "detail": f"已触发监督挂起（{trig}），写工具已软锁。请立即把 data.supervision.packet 原样汇报给上级 L3。",
                    }
                return None

            rt.script_runner.on_action_hook = _l2_hook

        init_img = None
        init_mid = None
        init_img_ts: float | None = None
        cached_recent = rt.frame_cache.get_if_fresh_with_ts()
        if cached_recent is not None:
            init_img, recent_snap, init_img_ts = cached_recent
            init_mid = str(recent_snap.media_id)

        try:
            res = rt.script_runner.run_script(
                code,
                profile=eff_profile,
                summary=summary,
                max_actions=eff_max_actions,
                initial_img=init_img,
                initial_media_id=init_mid,
                initial_img_ts=init_img_ts,
            )
        finally:
            rt.script_runner.on_action_hook = prev_hook

        # Query foreground app once for both L0 trace and response metadata / snapshot sync
        fg_info: dict[str, Any] = {}
        try:
            fg_info = rt.driver.foreground_app() or {}
        except Exception:
            fg_info = {}

        # $0 L0 Cold Trace silent recording for meaningful completed runs
        if res.get("status") == "ok" and int(res.get("actions_done", 0)) >= 2:
            try:
                rt.roadbook_v2.record_episode_trace(
                    package=fg_info.get("package"),
                    app_name=(app or fg_info.get("package") or ""),
                    goal=summary or "run_script",
                    path_steps=list(res.get("recent_steps") or []),
                    ok=True,
                )
            except Exception:
                pass

        latest_mid = res.get("latest_media_id")
        latest_path_str = _safe_media_path(rt, latest_mid)
        if latest_mid and latest_path_str:
            try:
                from pathlib import Path

                lim = rt.media.load_image(str(latest_mid))
                sha_hex = hashlib.sha256(Path(latest_path_str).read_bytes()).hexdigest()
                from toco.core.types import ObservationSnapshot

                snap_obj = ObservationSnapshot(
                    media_id=str(latest_mid),
                    image_path=latest_path_str,
                    width=lim.size[0],
                    height=lim.size[1],
                    foreground_package=fg_info.get("package"),
                    foreground_activity=fg_info.get("activity"),
                    display_id=fg_info.get("display_id"),
                    frame_sha256=sha_hex,
                )
                rt._set_last_snapshot(snap_obj)
                rt.frame_cache.put(lim, snap_obj)
            except Exception:
                pass

        if latest_path_str:
            res["latest_screenshot_path"] = latest_path_str
        if fg_info.get("package"):
            res["foreground_package"] = fg_info.get("package")
        if fg_info.get("activity"):
            res["foreground_activity"] = fg_info.get("activity")

        st_raw = str(res.get("status") or "ok")
        if is_supervised_worker:
            if l2_triggered_sup:
                # Preserve exact Watchdog supervision packet (collage_media_id, collage_map, ledger) and severity
                trig_sup = l2_triggered_sup[-1]
                res["supervision"] = trig_sup
                if str(trig_sup.get("kind") or "") == "escalate":
                    st_raw = "escalated"
                else:
                    st_raw = "budget_paused"
            elif st_raw == "ok":
                rt.supervisor.reset_consecutive_errors()
            elif st_raw != "budget_paused":
                # Do not double-count intentional safety redlines or explicit script escalations as generic tool errors
                safety_reasons = {
                    "safety_redline_activity",
                    "safety_redline_popup",
                    "guard_safety_popup",
                    "guard_watch_hit",
                    "ad_popup",
                    "require_failed",
                    "flag_secure_screen",
                    "valuable_benefit_popup",
                    "script_escalated",
                }
                if str(res.get("reason") or "") not in safety_reasons:
                    err_sup = rt.supervisor.record_error(
                        tool="run_script",
                        reason=str(res.get("reason") or st_raw),
                        detail=str(res.get("detail") or ""),
                    )
                    if err_sup.get("active"):
                        res["supervision"] = err_sup
                        if err_sup.get("triggered"):
                            st_raw = "escalated"

        env_status = {
            "ok": "ok",
            "budget_paused": "checkpoint",
            "escalated": "escalate",
        }.get(st_raw, "error")
        env = ResultEnvelope(
            ok=st_raw == "ok",
            status=env_status,  # type: ignore[arg-type]
            run_id=str(res.get("run_id") or rt.recorder.current_parent_id),
            tool="run_script",
            summary=res.get("detail") or (f"run_script 完成（{res.get('actions_done', 0)} 步动作）。" if st_raw == "ok" else str(res.get("reason"))),
            data=res,
            screenshot_id=latest_mid,
            screenshot_path=latest_path_str,
            duration_ms=float(res.get("duration_ms") or 0.0),
        )
        should_show_img = bool(include_screenshot and latest_mid)
        return _envelope_to_mcp_content(rt, env, include_image=should_show_img, preserve_full_resolution=True)

    @server.tool(structured_output=False)
    def query_roadbook(
        app: str | None = None,
        goal: str = "",
        pages: list[str] | None = None,
        macros: list[str] | None = None,
        include_macros: bool = False,
        include_atlas: bool = False,
        outline_only: bool = False,
        top_k: int = 3,
    ) -> list[mcp_types.TextContent]:
        """统一路书导航、透明宏拆盒与零向量库混合搜索（v5.3）：
        - `query_roadbook()`（全部留空）：列出本地所有已建档 App 的总目录摘要；
        - `query_roadbook(app="设置")`：返回 `index.md` 认知总览 + 用户个人经验 + 页面目录（短 `macros.py` 自动附带真实源码，长文件附宏目录）；
        - `query_roadbook(app="设置", goal="关闭某App后台偷跑")`：App 内「加权 BM25+2gram + 决策模型（Decision）」混合语义搜索，返回 Top 页面全文 + 父链面包屑路径 + 匹配宏 AST 切片源码 + 次相关页面目录；
        - `query_roadbook(app="设置", pages=["wireless_debugging"], macros=["search_setting"])`：0 次外部 API，精准点名直读页面与宏源码；
        - `query_roadbook(goal="把通知消息红点关掉")`（`app` 留空或 `"*"`）：跨全部 App 全局搜索（覆盖页面、用户经验、宏与 L1 温记忆）；
        - `query_roadbook(app="_device", include_macros=True)`：随时透明查看设备级全局宏 `device_macros.py`；
        - 传 `outline_only=True` 仅返回目录与摘要，不展开正文以节省上下文。
        """
        data = rt.roadbook_v2.query_roadbook(
            app=app,
            goal=goal,
            pages=pages,
            macros=macros,
            include_macros=include_macros,
            include_atlas=include_atlas,
            outline_only=outline_only,
            top_k_nodes=top_k,
        )
        env = ResultEnvelope(
            ok=True,
            status="ok",
            run_id=rt.recorder.current_parent_id,
            tool="query_roadbook",
            summary=f"query_roadbook(app={app!r}, goal={goal[:30]!r}) -> tier={data.get('tier')}, found={data.get('found')}",
            data=data,
        )
        return _envelope_to_mcp_content(rt, env, include_image=False)

    @server.tool(structured_output=False)
    def add_user_tip(
        app: str,
        tip: str,
        app_name: str | None = None,
        slug: str | None = None,
        alias: str | None = None,
        packages: list[str] | None = None,
        supervisor_token: str | None = None,
    ) -> list[mcp_types.TextContent]:
        """独立沉淀**用户个人偏好/习惯**（如「查天气优先看体感温度与小时预报」「默认按相关性排序」；仅限 L3 主控调用，子任务托管期间须传入 `supervisor_token`）：自动去重并追加到 `apps/<slug>/index.md` 顶部「用户个人经验（最高优先级）」区块。注意：App 客观界面结构、图标名称或避坑规律请写入 `save_app_roadbook` 而非本工具。"""
        guard_env = _check_l3_only_allowed(rt, "add_user_tip", supervisor_token)
        if guard_env is not None:
            return _envelope_to_mcp_content(rt, guard_env, include_image=False)
        data = rt.roadbook_v2.add_user_tip(
            app=app,
            tip=tip,
            app_name=app_name,
            slug=slug,
            alias=alias,
            packages=packages,
        )
        ok = bool(data.get("ok"))
        env = ResultEnvelope(
            ok=ok,
            status="ok" if ok else "error",
            run_id=rt.recorder.current_parent_id,
            tool="add_user_tip",
            summary=(
                f"已沉淀用户经验至 `{data.get('slug')}`（added={data.get('added')}，共 {data.get('total_tips')} 条）。"
                if ok
                else str(data.get("error") or "add_user_tip failed")
            ),
            data=data,
        )
        return _envelope_to_mcp_content(rt, env, include_image=False)

    @server.tool(structured_output=False)
    def save_app_roadbook(
        slug: str,
        app_name: str | None = None,
        alias: str | None = None,
        aliases: list[str] | None = None,
        packages: list[str] | None = None,
        index_body: str | None = None,
        pages: dict[str, Any] | None = None,
        macros_code: str | None = None,
        append_macros_code: str | None = None,
        preserve_user_tips: bool = True,
        supervisor_token: str | None = None,
    ) -> list[mcp_types.TextContent]:
        """创建或增量更新目录化 App 路书（`apps/<slug>/{index.md, pages/*.md, macros.py}`；传 `slug="_device"` 可更新设备级全局宏；仅限 L3 主控调用，子任务托管期间须传入 `supervisor_token`）。
        - 规范结构（无需再去翻旧路书抄格式）：
          - `index_body`：精炼写清 `## 用户个人经验（最高优先级）`（保留占位）、`## App 组织与交互心智`、`## 页面导航地图`、`## 全局避坑`（勿写入个人私有配置名/账号数据或未点击菜单臆测）；
          - `pages` 推荐传结构化 dict：`{"home": {"title": "首页", "parent": "", "path": "首页", "summary": "一句话概述", "aliases": ["口语同义词"], "body": "含 exact_text / 三段式 intent / wait 档位与停止锚点的可编译规格"}}`（也兼容纯字符串并自动提取 `# H1` 标题）；
          - 切勿写入已废弃的 `method=` / `clear=True` / `press_key("ENTER")`；`macros_code` 落盘前自动经过沙盒 AST 校验；默认 `preserve_user_tips=True`。
        """
        guard_env = _check_l3_only_allowed(rt, "save_app_roadbook", supervisor_token)
        if guard_env is not None:
            return _envelope_to_mcp_content(rt, guard_env, include_image=False)
        data = rt.roadbook_v2.save_app_roadbook(
            slug=slug,
            app_name=app_name,
            alias=alias,
            aliases=aliases,
            packages=packages,
            index_body=index_body,
            pages=pages,
            macros_code=macros_code,
            append_macros_code=append_macros_code,
            preserve_user_tips=preserve_user_tips,
        )
        ok = bool(data.get("ok"))
        env = ResultEnvelope(
            ok=ok,
            status="ok" if ok else "error",
            run_id=rt.recorder.current_parent_id,
            tool="save_app_roadbook",
            summary=(
                f"已保存目录化路书 `{data.get('slug')}`（更新页={len(data.get('written_pages') or [])}，总页数={data.get('total_pages', 0)}，宏={data.get('n_macros', 0)}）。"
                if ok
                else str(data.get("error") or "save_app_roadbook failed")
            ),
            data=data,
        )
        return _envelope_to_mcp_content(rt, env, include_image=False)

    @server.tool(structured_output=False)
    def touch_up(
        touch_id: str | None = None,
        cancel: bool = False,
        wait_after_s: float = 0.40,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """流式触控 [3/3 松手]：配合 `touch_down`（以及可选的 `touch_move` / `move_until`）使用，抬起（或取消）当前按住的手指，并返回松手后的最终截图。"""
        lock_pkt = rt.supervisor.check_write_allowed()
        if lock_pkt is not None:
            return _envelope_to_mcp_content(rt, _supervision_locked_envelope(rt, "touch_up", lock_pkt), include_image=False)
        env = rt.actions.touch_up(touch_id, cancel=cancel, wait_after_s=wait_after_s)
        env = _record_supervised_step(rt, env, tool_name="touch_up", args_brief=f"cancel={cancel}")
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def need_human(
        reason: str,
        instruction: str,
        category: Literal["auth", "otp", "captcha", "payment", "general"] = "general",
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """标记需人工接管节点（密码、验证码、人机校验、支付确认或高风险弹窗），截屏存档并返回 `status='need_human'`（非阻塞工具，调用后须立刻停止操作并向用户或上级汇报）。"""
        env = rt.actions.need_human(reason=reason, instruction=instruction, category=category)
        return _envelope_to_mcp_content(rt, env)

    @server.tool(structured_output=False)
    def inspect_run(
        run_id: str = "latest",
        mode: Literal["children", "detail"] = "children",
        only_abnormal: bool = False,
        limit: int = 20,
    ) -> list[mcp_types.TextContent]:
        """渐进式文件夹日志审计：mode='children' 列出子节点摘要（`limit` 默认 20，传 `0` 列出全部），mode='detail' 查看单节点输入输出与产物 ID。"""
        env = rt.readonly.inspect_run(run_id, mode=mode, only_abnormal=only_abnormal, limit=limit)
        return _envelope_to_mcp_content(rt, env, include_image=False, strip_raw_pixels=False)

    @server.tool(structured_output=False)
    def view_image(media_id: str) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """按历史 `media_id` 调阅截图、诊断拼图或定位预览图（提示：若上一步工具已直接返回本地 `screenshot_path` 或 `data.snapshots.<tag>.path` 且当前环境具备 `read_file`，直接 `read_file(path)` 即可，无需多绕一轮调本工具）。"""
        return _envelope_to_mcp_content(
            rt, rt.readonly.view_image(media_id), preserve_full_resolution=True, force_inline_image=True
        )

    @server.tool(structured_output=False)
    def subtask_control(
        action: Literal["start", "report", "takeover", "resume", "finish", "status", "inspect_step"] = "status",
        goal: str = "",
        supervision: Literal["autonomous", "strict"] = "autonomous",
        checkpoint_every: int | None = None,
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
        supervisor_token: str | None = None,
    ) -> list[mcp_types.TextContent | mcp_types.ImageContent]:
        """L3 主控 ↔ L2 子智能体（`toco-operator`）双档协同监督与看门狗闸门（SQLite WAL 跨进程同步）：
        - `supervision="autonomous"`（只读查信息/短程探路默认档）：默认 `checkpoint_every=25`，平时仅靠后台 0-Token 看门狗（静止/成环）+ 搭便车安全红线守卫静默兜底，不频繁打扰 L3，完工交精简结论与关键证据图；
        - `supervision="strict"`（高风险写操作/精细步进档）：默认 `checkpoint_every=9`，每 9 步定时巡检挂起并生成 3×3 增量过程拼图。
        - `start` 会返回 `supervisor_token`（仅 L3 留存，勿透露给 L2）；子任务激活期间，`takeover` / `resume` / `finish` 以及 L3 专属工具（`save_app_roadbook` / `add_user_tip` / `inspect_subagent_brief`）须携带此 token 防止 L2 越权调用。
        """
        eff_ckpt = checkpoint_every if checkpoint_every is not None else (25 if supervision == "autonomous" else 9)
        if action == "start":
            try:
                data = rt.supervisor.start(
                    goal=goal,
                    checkpoint_every=eff_ckpt,
                    unchanged_limit=unchanged_limit,
                    loop_window=loop_window,
                    loop_repeat=loop_repeat,
                    max_handoffs=max_handoffs,
                    supervisor_token=supervisor_token,
                )
            except PermissionError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="blocked",
                    run_id=rt.recorder.current_parent_id,
                    tool="subtask_control",
                    error_code="SUPERVISOR_TOKEN_REQUIRED",
                    summary=str(exc),
                )
                return _envelope_to_mcp_content(rt, env, include_image=False)
            data["supervision_mode"] = supervision
            env = ResultEnvelope(
                ok=True,
                status="ok",
                run_id=rt.recorder.current_parent_id,
                tool="subtask_control",
                summary=(
                    f"已开启协同子任务监控（supervision={supervision}, checkpoint_every={data['checkpoint_every']}, "
                    f"unchanged_limit={data['unchanged_limit']}, supervisor_token={data['supervisor_token']}；"
                    "后续 takeover/resume/finish 须携带此 token，勿透露给 L2）。"
                ),
                data=data,
            )
            return _envelope_to_mcp_content(rt, env, include_image=False)

        if action == "report":
            last_snap = rt._get_last_snapshot()
            try:
                pkt = rt.supervisor.report(
                    summary=summary,
                    answer=answer,
                    latest_media_id=last_snap.media_id if last_snap else None,
                )
            except ValueError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=rt.recorder.current_parent_id,
                    tool="subtask_control",
                    error_code="NO_ACTIVE_SUBTASK",
                    summary=str(exc),
                )
                return _envelope_to_mcp_content(rt, env, include_image=False)
            cmid = pkt.get("collage_media_id")
            cpath = _safe_media_path(rt, cmid)
            if cpath:
                pkt["collage_path"] = cpath
            env = ResultEnvelope(
                ok=True,
                status="checkpoint",
                run_id=rt.recorder.current_parent_id,
                tool="subtask_control",
                summary="已生成 L3 终局验收包并软锁写工具；请立即把 data.supervision 回执发给上级 L3 验收。",
                data={"supervision": pkt},
                screenshot_id=cmid,
                screenshot_path=cpath,
            )
            return _envelope_to_mcp_content(rt, env, include_image=False)

        if action in ("takeover", "resume", "finish") and rt.supervisor.is_active():
            if not rt.supervisor.verify_token(supervisor_token):
                env = ResultEnvelope(
                    ok=False,
                    status="blocked",
                    run_id=rt.recorder.current_parent_id,
                    tool="subtask_control",
                    error_code="SUPERVISOR_TOKEN_REQUIRED",
                    summary=(
                        f"执行 `subtask_control(action={action!r})` 需要提供发起方 L3 在 `start` 时获得的 `supervisor_token`"
                        "（L2 子智能体严禁自行解锁或结束监管，请立即向 L3 汇报）。"
                    ),
                )
                return _envelope_to_mcp_content(rt, env, include_image=False)

        if action == "takeover":
            try:
                data = rt.supervisor.takeover(reason=handover_note or summary)
            except ValueError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=rt.recorder.current_parent_id,
                    tool="subtask_control",
                    error_code="NO_ACTIVE_SUBTASK",
                    summary=str(exc),
                )
                return _envelope_to_mcp_content(rt, env, include_image=False)
            latest_mid: str | None = None
            latest_path: str | None = None
            try:
                live_env = rt.readonly.observe()
                if live_env.ok and live_env.screenshot_id:
                    latest_mid = live_env.screenshot_id
                    latest_path = live_env.screenshot_path
                    data["latest_media_id"] = latest_mid
                    if latest_path:
                        data["latest_screenshot_path"] = latest_path
                    if live_env.data.get("foreground_package"):
                        data["foreground_package"] = live_env.data.get("foreground_package")
                    if live_env.data.get("foreground_activity"):
                        data["foreground_activity"] = live_env.data.get("foreground_activity")
            except Exception:
                latest_mid = None
            if not latest_mid:
                latest_mid = data.get("latest_media_id")
                if not latest_mid:
                    last_snap = rt._get_last_snapshot()
                    latest_mid = last_snap.media_id if last_snap else None
                    if latest_mid:
                        data["latest_media_id"] = latest_mid
                if latest_mid:
                    latest_path = _safe_media_path(rt, latest_mid)
                    if latest_path:
                        data["latest_screenshot_path"] = latest_path
            env = ResultEnvelope(
                ok=True,
                status="ok",
                run_id=rt.recorder.current_parent_id,
                tool="subtask_control",
                summary=data["message"],
                data=data,
                screenshot_id=latest_mid,
                screenshot_path=latest_path,
            )
            return _envelope_to_mcp_content(
                rt,
                env,
                include_image=bool(include_image and latest_mid),
                preserve_full_resolution=True,
            )

        if action == "resume":
            try:
                data = rt.supervisor.resume(
                    checkpoint_every=(
                        checkpoint_every if (checkpoint_every is not None and checkpoint_every > 0) else None
                    ),
                    handover_note=handover_note,
                )
            except ValueError as exc:
                env = ResultEnvelope(
                    ok=False,
                    status="error",
                    run_id=rt.recorder.current_parent_id,
                    tool="subtask_control",
                    error_code="NO_ACTIVE_SUBTASK",
                    summary=str(exc),
                )
                return _envelope_to_mcp_content(rt, env, include_image=False)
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
                screenshot_path=_safe_media_path(rt, chosen_mid),
            )
            return _envelope_to_mcp_content(
                rt,
                env,
                include_image=bool(include_image and chosen_mid),
                preserve_full_resolution=True,
            )

        data = rt.supervisor.get_status(ensure_collage=bool(include_image))
        chosen_mid = data.get("collage_media_id") or data.get("latest_media_id")
        env = ResultEnvelope(
            ok=True,
            status="ok",
            run_id=rt.recorder.current_parent_id,
            tool="subtask_control",
            summary=f"子任务状态：{data['status']}（总步数 {data['total_steps']}，距巡检 {data['steps_since_checkpoint']}/{data['checkpoint_every']}）。",
            data=data,
            screenshot_id=str(chosen_mid) if chosen_mid else None,
            screenshot_path=_safe_media_path(rt, str(chosen_mid) if chosen_mid else None),
        )
        return _envelope_to_mcp_content(
            rt,
            env,
            include_image=bool(include_image and chosen_mid),
            preserve_full_resolution=True,
        )

    @server.tool(structured_output=False)
    def inspect_subagent_brief(
        conversation_id: str | None = None,
        transcript_path: str | None = None,
        since_step: int = 0,
        max_actions: int = 60,
        include_git_diff: bool = False,
        cwd: str | None = None,
        include_supervision: bool = True,
        brain_root: str | None = None,
        supervisor_token: str | None = None,
    ) -> list[mcp_types.TextContent]:
        """进程外提取子智能体轨迹简报（仅限 L3 主控按需调用；子任务托管期间须传入 `supervisor_token`）：
        从磁盘 `transcript.jsonl` 物理剔除私有 `thinking` 思维链与冗长原始输出，
        保留全量工具调用序列（增量巡检默认零省略，超 `max_actions` 才防爆折叠）、
        报错统计、Token 账单与关键媒体 ID，压成几百 Token 的结构化简报。
        """
        guard_env = _check_l3_only_allowed(rt, "inspect_subagent_brief", supervisor_token)
        if guard_env is not None:
            return _envelope_to_mcp_content(rt, guard_env, include_image=False)
        from pathlib import Path

        root = Path(brain_root).expanduser() if brain_root else DEFAULT_BRAIN_ROOT
        try:
            tpath = resolve_transcript_path(
                conversation_id=conversation_id,
                transcript_path=transcript_path,
                brain_root=root,
            )
            brief = parse_transcript_brief(
                tpath,
                since_step=max(0, int(since_step)),
                max_actions=max(1, int(max_actions)),
                include_git_diff=bool(include_git_diff),
                cwd=cwd,
            )
            markdown = render_markdown(brief)
        except (FileNotFoundError, ValueError) as exc:
            env = ResultEnvelope(
                ok=False,
                status="not_found",
                run_id=rt.recorder.current_parent_id,
                tool="inspect_subagent_brief",
                error_code="TRANSCRIPT_NOT_FOUND",
                summary=str(exc),
            )
            return _envelope_to_mcp_content(rt, env, include_image=False)

        payload_data: dict[str, Any] = {
            "conversation_id": brief.conversation_id,
            "is_subagent": brief.is_subagent,
            "parent_conversation_id": brief.parent_conversation_id,
            "step_range": list(brief.step_range),
            "next_since_step": brief.step_range[1] + 1,
            "total_tool_calls": brief.total_tool_calls,
            "errors_count": len(brief.errors),
            "stripped_thinking_entries": brief.stripped_thinking_entries,
            "stripped_thinking_chars": brief.stripped_thinking_chars,
            "brief_est_tokens": estimate_tokens(markdown),
            "source_est_tokens": brief.source_est_tokens,
            "collage_media_ids": brief.collage_media_ids,
            "latest_media_id": brief.latest_media_id,
            "brief_markdown": markdown,
        }
        if include_supervision:
            sup_status = rt.supervisor.get_status()
            if sup_status.get("status") != "idle" or sup_status.get("total_steps", 0) > 0:
                payload_data["supervision"] = {
                    "status": sup_status.get("status"),
                    "total_steps": sup_status.get("total_steps"),
                    "steps_since_checkpoint": sup_status.get("steps_since_checkpoint"),
                    "checkpoint_every": sup_status.get("checkpoint_every"),
                    "latest_media_id": sup_status.get("latest_media_id"),
                }

        env = ResultEnvelope(
            ok=True,
            status="ok",
            run_id=rt.recorder.current_parent_id,
            tool="inspect_subagent_brief",
            summary=(
                f"已提取 {brief.conversation_id[:8]} 简报（steps {brief.step_range[0]}..{brief.step_range[1]}，"
                f"{brief.total_tool_calls} tools，{len(brief.errors)} errors，~{payload_data['brief_est_tokens']} tok）"
            ),
            data=payload_data,
        )
        return _envelope_to_mcp_content(rt, env, include_image=False)

    return server


def main() -> None:
    server = build_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
