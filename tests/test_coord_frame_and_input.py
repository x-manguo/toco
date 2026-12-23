"""Tests for zoom-local coord_frame tapping, safe type_text hide_keyboard, and Shell B final-turn/telemetry."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from PIL import Image
import pytest

from tests.test_tools_e2e import AlwaysCenterDecisionClient, FakeDeviceDriver
from toco.config import TocoSettings
from toco.core.types import Locator, TocoValidationError
from toco.hosts.mcp_server import build_mcp_server
from toco.runtime.controller import TocoRuntime
from toco.storage.media import MediaStore


class ConfigurableImeDriver(FakeDeviceDriver):
    """FakeDeviceDriver with controllable screen orientation and IME visibility."""

    def __init__(self, *, ime_visible: bool | None = True, size: tuple[int, int] = (1080, 2400)):
        super().__init__(change_screen_on_action=True)
        self.ime_visible = ime_visible
        self.screen_size = size

    def screenshot(self) -> Image.Image:
        c = (30 + (self.frame_idx * 40) % 200, 60, 120)
        return Image.new("RGB", self.screen_size, c)

    def is_ime_visible(self) -> bool | None:
        return self.ime_visible


def test_locator_rejects_coord_frame_on_vision_kind():
    with pytest.raises(ValueError, match="coord_frame"):
        Locator(kind="vision", instruction="Save", coord_frame="crop_zoom_abc")


def test_media_store_crop_mapping_chained_and_orientation_guard(tmp_path: Path):
    store = MediaStore(tmp_path / "media")
    # Level 1 zoom: [200, 300, 600, 700] on portrait 1080x2400
    m1 = store.register_crop(
        "crop_1",
        source_media_id="frame_root",
        box_norm=[200.0, 300.0, 600.0, 700.0],
        source_size=(1080, 2400),
    )
    assert m1["depth"] == 1
    assert m1["full_box_norm"] == [200.0, 300.0, 600.0, 700.0]

    fx, fy, _ = store.map_crop_point_to_full_norm("crop_1", 500.0, 250.0, current_size=(1080, 2400))
    assert fx == pytest.approx(400.0)
    assert fy == pytest.approx(400.0)

    # Level 2 chained zoom: bottom-right quadrant [500, 500, 1000, 1000] of crop_1 -> [400, 500, 600, 700]
    m2 = store.register_crop(
        "crop_2",
        source_media_id="crop_1",
        box_norm=[500.0, 500.0, 1000.0, 1000.0],
        source_size=(900, 900),
    )
    assert m2["depth"] == 2
    assert m2["full_box_norm"] == pytest.approx([400.0, 500.0, 600.0, 700.0])

    fx2, fy2, _ = store.map_crop_point_to_full_norm("crop_2", 500.0, 500.0, current_size=(1080, 2400))
    assert fx2 == pytest.approx(500.0)
    assert fy2 == pytest.approx(600.0)

    # Unknown coord_frame rejected
    with pytest.raises(TocoValidationError, match="Unknown coord_frame"):
        store.map_crop_point_to_full_norm("nonexistent", 500.0, 500.0)

    # Landscape orientation mismatch rejected
    with pytest.raises(TocoValidationError, match="orientation mismatch"):
        store.map_crop_point_to_full_norm("crop_1", 500.0, 500.0, current_size=(2400, 1080))


def test_runtime_crop_zoom_and_chained_coord_frame_tap(tmp_path: Path):
    driver = ConfigurableImeDriver(size=(1080, 2400))
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=driver,
        decision_client=AlwaysCenterDecisionClient(),
        session_title="coord_frame_e2e",
    )
    try:
        obs = rt.readonly.observe()
        assert obs.ok and obs.screenshot_id

        # 1st-level zoom: [200, 300, 600, 700]
        z1 = rt.readonly.crop_zoom([200, 300, 600, 700], media_id=obs.screenshot_id, upscale_to=900)
        assert z1.ok and z1.screenshot_id
        assert z1.data["coord_frame_id"] == z1.screenshot_id
        assert z1.data["zoom_depth"] == 1

        # Tap local (500, 250) inside z1 -> full norm (400, 400) -> pixel (432, 960)
        t1 = rt.actions.tap(
            Locator(kind="coord", x=500, y=250, coord_frame=z1.screenshot_id),
            wait_after_s=0.0,
        )
        assert t1.ok
        assert t1.data["locator_backend"] == "coord_crop"
        assert driver.taps[-1] == (432, 960)

        # 2nd-level chained zoom: [500, 500, 1000, 1000] inside z1 -> full norm [400, 500, 600, 700]
        z2 = rt.readonly.crop_zoom([500, 500, 1000, 1000], media_id=z1.screenshot_id, upscale_to=900)
        assert z2.ok and z2.screenshot_id
        assert z2.data["zoom_depth"] == 2
        assert z2.data["full_box_norm"] == pytest.approx([400.0, 500.0, 600.0, 700.0], abs=0.5)

        # Tap local (500, 500) inside z2 -> full norm (500, 600) -> within 1px of (540, 1440)
        t2 = rt.actions.tap(
            Locator(kind="coord", x=500, y=500, coord_frame=z2.screenshot_id),
            wait_after_s=0.0,
        )
        assert t2.ok
        tx2, ty2 = driver.taps[-1]
        assert abs(tx2 - 540) <= 1 and abs(ty2 - 1440) <= 1

        # Orientation change blocks stale coord_frame tap
        driver.screen_size = (2400, 1080)
        rt.readonly.observe()
        t_err = rt.actions.tap(
            Locator(kind="coord", x=500, y=500, coord_frame=z1.screenshot_id),
            wait_after_s=0.0,
        )
        assert not t_err.ok
        assert "orientation mismatch" in t_err.summary
    finally:
        rt.close()


@pytest.mark.parametrize(
    ("ime_visible", "expect_back", "expect_hidden", "expect_reason"),
    [
        (True, True, True, "ime_dismissed"),
        (False, False, False, "ime_already_hidden"),
        (None, False, False, "ime_state_unavailable"),
    ],
)
def test_type_text_safe_hide_keyboard(
    tmp_path: Path,
    ime_visible: bool | None,
    expect_back: bool,
    expect_hidden: bool,
    expect_reason: str,
):
    driver = ConfigurableImeDriver(ime_visible=ime_visible)
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=driver,
        decision_client=AlwaysCenterDecisionClient(),
        session_title="hide_kb_test",
    )
    try:
        env = rt.actions.type_text(
            "hello world",
            method="clipboard_ctrl_v",
            hide_keyboard=True,
            wait_after_s=0.0,
        )
        assert env.ok
        assert env.data["keyboard_hidden"] is expect_hidden
        assert env.data["keyboard_hide_reason"] == expect_reason
        if expect_back:
            assert driver.keys == ["back"]
        else:
            assert driver.keys == []
    finally:
        rt.close()


def test_mcp_exposes_coord_frame_and_hide_keyboard(tmp_path: Path):
    driver = ConfigurableImeDriver(ime_visible=True)
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=driver,
        decision_client=AlwaysCenterDecisionClient(),
        session_title="mcp_coord_frame",
    )
    server = build_mcp_server(rt)

    async def _run() -> None:
        tools = {t.name: t for t in await server.list_tools()}
        for name in ("tap", "long_press", "type_text", "touch_down", "touch_move"):
            schema = getattr(tools[name], "input_schema", None) or getattr(tools[name], "inputSchema", {})
            props = schema.get("properties", {})
            assert "coord_frame" in props, f"{name} missing coord_frame in MCP schema"
        tt_schema = getattr(tools["type_text"], "input_schema", None) or getattr(tools["type_text"], "inputSchema", {})
        assert "hide_keyboard" in tt_schema.get("properties", {})

        obs_res = await server.call_tool("observe", {})
        obs_env = json.loads(obs_res.content[0].text)

        z_res = await server.call_tool(
            "crop_zoom",
            {"x0": 0, "y0": 0, "x1": 500, "y1": 500, "media_id": obs_env["screenshot_id"]},
        )
        z_env = json.loads(z_res.content[0].text)
        crop_id = z_env["screenshot_id"]

        tap_res = await server.call_tool(
            "tap",
            {"x": 500, "y": 500, "coord_frame": crop_id, "wait_after_s": 0.0},
        )
        tap_env = json.loads(tap_res.content[0].text)
        assert tap_env["ok"] is True
        assert tap_env["data"]["locator_backend"] == "coord_crop"
        tx, ty = driver.taps[-1]
        assert abs(tx - 270) <= 1 and abs(ty - 600) <= 1

    try:
        asyncio.run(_run())
    finally:
        rt.close()


def test_vertex_agent_final_finish_turn_and_telemetry(tmp_path: Path):
    pytest.importorskip("requests")
    from benchmarks.androidworld.vertex_agent import TocoVertexAgent

    driver = ConfigurableImeDriver(ime_visible=True)
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=driver,
        decision_client=AlwaysCenterDecisionClient(),
        session_title="vertex_final_turn",
    )

    class ScriptedVertexLLM:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self._idx = 0
            self._script = [
                # Turn 1: tap #1 (step 1/2), simulate 2 attempts (1 transient 429 retry)
                {
                    "ok": True,
                    "latency_ms": 5120.0,
                    "req_ms": 1100.0,
                    "attempts": 2,
                    "payload_kb": 182.4,
                    "attempt_details": [
                        {"attempt": 1, "http_status": 429, "req_ms": 300.0, "backoff_ms": 2000.0},
                        {"attempt": 2, "http_status": 200, "req_ms": 1100.0},
                    ],
                    "data": {
                        "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 50},
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [{"functionCall": {"name": "tap", "args": {"x": 200, "y": 300, "wait_after_s": 0.0}}}],
                                }
                            }
                        ],
                    },
                },
                # Turn 2: emits TWO taps when only 1 action step remains -> 2nd must be blocked!
                {
                    "ok": True,
                    "latency_ms": 950.0,
                    "req_ms": 950.0,
                    "attempts": 1,
                    "payload_kb": 240.0,
                    "attempt_details": [{"attempt": 1, "http_status": 200, "req_ms": 950.0}],
                    "data": {
                        "usageMetadata": {"promptTokenCount": 1200, "candidatesTokenCount": 60},
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {"functionCall": {"name": "tap", "args": {"x": 500, "y": 500, "wait_after_s": 0.0}}},
                                        {"functionCall": {"name": "tap", "args": {"x": 800, "y": 800, "wait_after_s": 0.0}}},
                                    ],
                                }
                            }
                        ],
                    },
                },
                # Turn 3: final finish_task-only turn!
                {
                    "ok": True,
                    "latency_ms": 620.0,
                    "req_ms": 620.0,
                    "attempts": 1,
                    "payload_kb": 260.0,
                    "attempt_details": [{"attempt": 1, "http_status": 200, "req_ms": 620.0}],
                    "data": {
                        "usageMetadata": {"promptTokenCount": 1300, "candidatesTokenCount": 30},
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "name": "finish_task",
                                                "args": {"status": "completed", "summary": "Done on final step"},
                                            }
                                        }
                                    ],
                                }
                            }
                        ],
                    },
                },
            ]

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            self.calls.append({"contents": contents, "tools": tools})
            resp = self._script[self._idx]
            self._idx += 1
            return resp

    try:
        fake_llm = ScriptedVertexLLM()
        agent = TocoVertexAgent(rt, fake_llm)  # type: ignore[arg-type]
        res = agent.run_task("Complete a 2-step test task", max_action_steps=2)

        assert res.finished is True
        assert res.status == "completed"
        assert res.action_steps == 2
        assert len(driver.taps) == 2  # 3rd tap was blocked before reaching driver!

        # Turn 3 must have exposed ONLY finish_task
        turn3_tool_names = [d["name"] for d in fake_llm.calls[2]["tools"][0]["functionDeclarations"]]
        assert turn3_tool_names == ["finish_task"]

        # Verify retry telemetry captured on turn 1 and omitted on single-attempt turns
        t1_trace = res.trace[0]
        assert t1_trace["llm_attempts"] == 2
        assert t1_trace["llm_req_ms"] == 1100.0
        assert t1_trace["llm_payload_kb"] == 182.4
        assert len(t1_trace["llm_attempt_details"]) == 2

        # Blocked 2nd tap in turn 2 must appear with ok=False in trace
        blocked_trace = [t for t in res.trace if t.get("turn") == 2 and t.get("ok") is False]
        assert len(blocked_trace) == 1
        assert "llm_attempt_details" not in blocked_trace[0]
    finally:
        rt.close()


def test_double_tap_and_60s_touch_ttl_runtime_and_mcp(tmp_path: Path):
    driver = ConfigurableImeDriver(size=(1080, 2400))
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=driver,
        decision_client=AlwaysCenterDecisionClient(),
        session_title="dtap_ttl_test",
    )
    server = build_mcp_server(rt)

    try:
        obs = rt.readonly.observe()
        z1 = rt.readonly.crop_zoom([0, 0, 500, 500], media_id=obs.screenshot_id)
        dt = rt.actions.double_tap(
            Locator(kind="coord", x=500, y=500, coord_frame=z1.screenshot_id),
            interval_ms=25,
            wait_after_s=0.0,
        )
        assert dt.ok
        assert dt.data["locator_backend"] == "coord_crop"
        assert len(driver.taps) == 2
        assert driver.taps[0] == driver.taps[1]
        assert abs(driver.taps[0][0] - 270) <= 1 and abs(driver.taps[0][1] - 600) <= 1

        async def _check_mcp() -> None:
            tools = {t.name: t for t in await server.list_tools()}
            assert "double_tap" not in tools
            assert "tap" in tools
            tap_schema = getattr(tools["tap"], "input_schema", None) or getattr(tools["tap"], "inputSchema", {})
            assert "coord_frame" in tap_schema.get("properties", {})
            assert "count" in tap_schema.get("properties", {})
            td_schema = getattr(tools["touch_down"], "input_schema", None) or getattr(tools["touch_down"], "inputSchema", {})
            assert td_schema["properties"]["ttl_ms"]["default"] == 60000

            res = await server.call_tool(
                "tap",
                {"x": 500, "y": 500, "count": 2, "interval_ms": 20, "wait_after_s": 0.0},
            )
            env = json.loads(res.content[0].text)
            assert env["ok"] is True and env["tool"] == "tap"
            assert env["data"]["count"] == 2
            assert len(driver.taps) == 4

        asyncio.run(_check_mcp())
    finally:
        rt.close()


def test_vertex_agent_open_app_and_double_tap(tmp_path: Path):
    pytest.importorskip("requests")
    from benchmarks.androidworld.vertex_agent import TocoVertexAgent

    driver = ConfigurableImeDriver(ime_visible=False)
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=driver,
        decision_client=AlwaysCenterDecisionClient(),
        session_title="vertex_open_app",
    )
    launched_apps: list[str] = []

    class ScriptedLLM:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self._idx = 0
            self._script = [
                {
                    "ok": True,
                    "latency_ms": 500.0,
                    "req_ms": 500.0,
                    "attempts": 1,
                    "payload_kb": 120.0,
                    "data": {
                        "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 20},
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {"functionCall": {"name": "open_app", "args": {"app_name": "markor", "wait_after_s": 0.0}}}
                                    ],
                                }
                            }
                        ],
                    },
                },
                {
                    "ok": True,
                    "latency_ms": 400.0,
                    "req_ms": 400.0,
                    "attempts": 1,
                    "payload_kb": 140.0,
                    "data": {
                        "usageMetadata": {"promptTokenCount": 600, "candidatesTokenCount": 20},
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {"functionCall": {"name": "double_tap", "args": {"x": 500, "y": 500, "interval_ms": 20, "wait_after_s": 0.0}}}
                                    ],
                                }
                            }
                        ],
                    },
                },
                {
                    "ok": True,
                    "latency_ms": 300.0,
                    "req_ms": 300.0,
                    "attempts": 1,
                    "payload_kb": 150.0,
                    "data": {
                        "usageMetadata": {"promptTokenCount": 650, "candidatesTokenCount": 20},
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {"functionCall": {"name": "finish_task", "args": {"status": "completed", "summary": "Done"}}}
                                    ],
                                }
                            }
                        ],
                    },
                },
            ]

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            self.calls.append({"contents": contents, "tools": tools})
            resp = self._script[self._idx]
            self._idx += 1
            return resp

    try:
        # Without open_app_fn, open_app must NOT be exposed
        agent_no_open = TocoVertexAgent(rt, ScriptedLLM())  # type: ignore[arg-type]
        names_no_open = {d["name"] for d in agent_no_open._tools[0]["functionDeclarations"]}
        assert "open_app" not in names_no_open
        assert "double_tap" in names_no_open

        # With open_app_fn, open_app IS exposed and works end-to-end
        fake_llm = ScriptedLLM()
        agent = TocoVertexAgent(
            rt,
            fake_llm,  # type: ignore[arg-type]
            open_app_fn=lambda name: (launched_apps.append(name) or {"launched": name}),
        )
        names_with_open = {d["name"] for d in agent._tools[0]["functionDeclarations"]}
        assert "open_app" in names_with_open

        res = agent.run_task("Open Markor and double tap center", max_action_steps=5)
        assert res.finished is True
        assert res.action_steps == 2
        assert launched_apps == ["markor"]
        assert len(driver.taps) == 2
        assert res.trace[0]["tool"] == "open_app"
        assert res.trace[0]["screenshot_id"]
        assert res.trace[1]["tool"] == "double_tap"
    finally:
        rt.close()


def test_swipe_direction_safe_band_and_explicit_unrestricted(tmp_path: Path):
    driver = ConfigurableImeDriver(size=(1080, 2400))
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=driver,
        decision_client=AlwaysCenterDecisionClient(),
        session_title="swipe_band_test",
    )
    try:
        # Large distance direction="down" stays inside safe content band [220, 820]
        sw_dir = rt.actions.swipe(direction="down", distance=0.7, wait_after_s=0.0)
        assert sw_dir.ok
        assert sw_dir.data["start_norm"][1] == pytest.approx(220.0)
        assert sw_dir.data["end_norm"][1] == pytest.approx(820.0)

        # Explicit start/end coordinates remain completely unrestricted (e.g. pulling status bar from y=15)
        sw_exp = rt.actions.swipe(start_x=500, start_y=15, end_x=500, end_y=700, duration_ms=160, wait_after_s=0.0)
        assert sw_exp.ok
        assert sw_exp.data["start_norm"] == [500.0, 15.0]
        assert sw_exp.data["end_norm"] == [500.0, 700.0]
    finally:
        rt.close()


def test_adb_driver_swipe_anti_fling_vs_fast_fling():
    from toco.core.types import DeviceIdentity
    from toco.devices.adb.driver import AdbDriver

    drv = AdbDriver(serial="fake-emu")
    drv._identity = DeviceIdentity(
        driver="adb",
        serial="fake-emu",
        model="Pixel 6",
        logical_display_id="0",
        physical_display_id="0",
        screen_width=1080,
        screen_height=2400,
        capabilities=[],
    )
    shell_calls: list[tuple[Any, ...]] = []
    adb_calls: list[tuple[Any, ...]] = []
    drv.connect = lambda force_refresh=False: drv._identity  # type: ignore[assignment]
    drv._shell = lambda *args, timeout_s=15.0: (shell_calls.append(args) or "")  # type: ignore[assignment]
    drv._adb = lambda *args, timeout_s=15.0: (adb_calls.append(args) or "")  # type: ignore[assignment]

    # Fast fling (<250ms) uses native `input swipe`
    drv.swipe(540, 1800, 540, 480, duration_ms=160)
    assert len(shell_calls) == 1
    assert shell_calls[0][:4] == ("input", "-d", "0", "swipe")
    assert len(adb_calls) == 0

    # Controlled scroll (>=250ms) uses batched motionevent with 28px slop-breaker + 140ms dwell + stationary MOVE before UP
    drv.swipe(540, 1800, 540, 600, duration_ms=350)
    assert len(adb_calls) == 1
    cmd = adb_calls[0][1]
    assert cmd.startswith("input -d 0 motionevent DOWN 540 1800 && input -d 0 motionevent MOVE 540 1772 && ")
    assert "sleep 0.140 && input -d 0 motionevent MOVE 540 600 && input -d 0 motionevent UP 540 600" in cmd


def test_vertex_agent_preserves_clipboard_and_slider_hint(tmp_path: Path):
    pytest.importorskip("requests")
    from benchmarks.androidworld.vertex_agent import TocoVertexAgent, build_vertex_tool_declarations

    class FakeGrpcClipboard:
        def __init__(self, initial: str) -> None:
            self.current = initial
            self.history: list[tuple[str, str]] = []

        def get_clipboard(self) -> str:
            self.history.append(("get", self.current))
            return self.current

        def set_clipboard(self, text: str) -> dict[str, Any]:
            self.current = text
            self.history.append(("set", text))
            return {"ok": True}

    clip = FakeGrpcClipboard("SECRET_CLIP_ILRmaKdNIH")

    class ClipAwareDriver(ConfigurableImeDriver):
        def set_clipboard(self, text: str) -> dict[str, Any]:
            clip.set_clipboard(text)
            return super().set_clipboard(text)

    driver = ClipAwareDriver(ime_visible=True)
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=driver,
        decision_client=AlwaysCenterDecisionClient(),
        session_title="clip_preserve_test",
    )
    try:
        # Tool declarations: slider hint present in benchmark harness; clipboard notice gated by preserve_clipboard
        decls_no_clip = {d["name"]: d["description"] for d in build_vertex_tool_declarations()[0]["functionDeclarations"]}
        decls_clip = {
            d["name"]: d["description"]
            for d in build_vertex_tool_declarations(preserve_clipboard=True)[0]["functionDeclarations"]
        }
        assert "drag past the track end" in decls_no_clip["swipe"]
        assert "saves and restores" not in decls_no_clip["type_text"]
        assert "saves and restores" in decls_clip["type_text"]

        agent = TocoVertexAgent(rt, llm_client=None, clipboard_bridge=clip)  # type: ignore[arg-type]
        resp, _ = agent._dispatch_tool(
            "type_text",
            {"text": "2023_09_08_note.txt", "method": "clipboard_ctrl_v", "wait_after_s": 0.0},
        )
        assert resp["ok"] is True
        # Original clipboard restored after typing, and NEVER leaked into LLM tool response
        assert clip.current == "SECRET_CLIP_ILRmaKdNIH"
        assert "SECRET_CLIP_ILRmaKdNIH" not in json.dumps(resp)
        assert clip.history == [
            ("get", "SECRET_CLIP_ILRmaKdNIH"),
            ("set", "2023_09_08_note.txt"),
            ("set", "SECRET_CLIP_ILRmaKdNIH"),
        ]

        # AndroidWorld run_python blocks host wall-clock reads while keeping date arithmetic working,
        # and tool description accurately lists preloaded helpers & out_img.
        py_desc = decls_no_clip["run_python"]
        for tok in ("`Image`", "`np`", "norm_to_px", "px_to_norm", "out_img", "host wall clock"):
            assert tok in py_desc, f"AndroidWorld run_python description missing {tok}"
        resp_clock, _ = agent._dispatch_tool("run_python", {"code": "result = str(datetime.date.today())"})
        assert resp_clock["ok"] is False
        assert "Host wall clock is disabled" in str(resp_clock.get("data", {}).get("error", ""))
        resp_arith, _ = agent._dispatch_tool(
            "run_python",
            {"code": "result = (datetime.date(2023, 10, 15) + datetime.timedelta(days=5)).isoformat()"},
        )
        assert resp_arith["ok"] is True
        assert resp_arith["data"]["result"] == "2023-10-20"
    finally:
        rt.close()


def test_swipe_explicit_coords_override_direction(tmp_path: Path):
    driver = ConfigurableImeDriver(size=(1080, 2400))
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=driver,
        decision_client=AlwaysCenterDecisionClient(),
        session_title="swipe_precedence_test",
    )
    try:
        # Pure direction="left" still works normally on center line y=500
        sw_left = rt.actions.swipe(direction="left", distance=0.5, wait_after_s=0.0)
        assert sw_left.ok
        assert sw_left.data["start_norm"] == [750.0, 500.0]
        assert sw_left.data["end_norm"] == [250.0, 500.0]

        # Passing BOTH direction and all 4 explicit coords honors explicit coords (no silent drop!)
        sw_both = rt.actions.swipe(
            direction="left",
            start_x=900,
            start_y=338,
            end_x=150,
            end_y=338,
            wait_after_s=0.0,
        )
        assert sw_both.ok
        assert sw_both.data["start_norm"] == [900.0, 338.0]
        assert sw_both.data["end_norm"] == [150.0, 338.0]
    finally:
        rt.close()


def test_record_video_runtime_mcp_and_vertex_inline(tmp_path: Path):
    driver = ConfigurableImeDriver(size=(540, 1200))
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=driver,
        decision_client=AlwaysCenterDecisionClient(),
        session_title="record_video_test",
    )
    server = build_mcp_server(rt)
    try:
        env = rt.readonly.record_video(duration_s=0.6, fps=2.0, max_edge=480)
        assert env.ok is True
        assert env.tool == "record_video"
        assert env.screenshot_id
        vid_id = env.data["video_id"]
        vid_path = Path(env.data["video_path"])
        assert vid_path.is_file()
        assert vid_path.stat().st_size > 200
        assert b"ftyp" in vid_path.read_bytes()[:64]
        assert env.data["frame_count"] >= 2
        assert env.data["video_resolution"][0] % 2 == 0
        assert env.data["video_resolution"][1] % 2 == 0

        vb64, vlen = rt.media.encode_video_b64(vid_id)
        assert vlen == vid_path.stat().st_size
        assert len(vb64) > 100

        async def _check_mcp() -> None:
            tools = {t.name: t for t in await server.list_tools()}
            assert "record_video" in tools
            res = await server.call_tool("record_video", {"duration_s": 0.5, "fps": 2.0, "max_edge": 360})
            payload = json.loads(res.content[0].text)
            assert payload["ok"] is True
            assert payload["data"]["video_id"].startswith("clip_")

        asyncio.run(_check_mcp())
    finally:
        rt.close()


def test_vertex_agent_record_video_inline_and_pruning(tmp_path: Path):
    pytest.importorskip("requests")
    from benchmarks.androidworld.vertex_agent import TocoVertexAgent

    driver = ConfigurableImeDriver(size=(540, 1200))
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=driver,
        decision_client=AlwaysCenterDecisionClient(),
        session_title="vertex_video_test",
    )
    try:
        class ScriptedVideoLLM:
            def __init__(self) -> None:
                self.seen_parts: list[Any] = []
                self._turn = 0

            def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
                self._turn += 1
                self.seen_parts.append(contents)
                if self._turn == 1:
                    fc = {"name": "record_video", "args": {"duration_s": 1.0, "fps": 2.0}}
                elif self._turn in (2, 3):
                    fc = {"name": "tap", "args": {"x": 500, "y": 500, "wait_after_s": 0.0}}
                else:
                    fc = {"name": "finish_task", "args": {"status": "completed", "summary": "Watched video"}}
                return {
                    "ok": True,
                    "latency_ms": 100.0,
                    "req_ms": 100.0,
                    "attempts": 1,
                    "payload_kb": 50.0,
                    "data": {
                        "usageMetadata": {"promptTokenCount": 200, "candidatesTokenCount": 10},
                        "candidates": [{"content": {"role": "model", "parts": [{"functionCall": fc}]}}],
                    },
                }

        fake_llm = ScriptedVideoLLM()
        agent = TocoVertexAgent(rt, fake_llm, keep_recent_images=2)  # type: ignore[arg-type]
        res = agent.run_task("Watch the screen video", max_action_steps=5)
        assert res.finished is True
        assert res.action_steps == 3
        # Turn 2 must contain BOTH video/mp4 and image/png inlineData
        turn2_fr_parts = fake_llm.seen_parts[1][-1]["parts"][0]["functionResponse"]["parts"]
        mimes = [p["inlineData"]["mimeType"] for p in turn2_fr_parts if "inlineData" in p]
        assert "video/mp4" in mimes
        assert "image/png" in mimes
        # By Turn 4 (after 2 subsequent taps with keep_recent_images=2), the earlier video must be pruned cleanly
        turn4_vid_resp = fake_llm.seen_parts[3][2]["parts"][0]["functionResponse"]
        assert "parts" not in turn4_vid_resp
        assert "screenshot_note" in turn4_vid_resp["response"]
    finally:
        rt.close()


def test_vertex_sse_chunk_merge_and_timeout_session_reset():
    requests = pytest.importorskip("requests")
    from benchmarks.androidworld.vertex_agent import VertexGemini4Client, _merge_sse_chunks

    merged = _merge_sse_chunks(
        [
            {
                "candidates": [{"content": {"role": "model", "parts": [{"thought": True, "text": "Step 1: "}]}}],
                "usageMetadata": {"trafficType": "ON_DEMAND"},
            },
            {
                "candidates": [{"content": {"role": "model", "parts": [{"thought": True, "text": "tap center"}]}}],
            },
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "functionCall": {"name": "tap", "args": {"x": 500, "y": 500}, "id": "call_1"},
                                    "thoughtSignature": "SIG_XYZ",
                                }
                            ],
                        }
                    }
                ],
            },
            {
                "candidates": [{"content": {"role": "model", "parts": [{"text": ""}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 23, "thoughtsTokenCount": 70},
            },
        ]
    )
    parts = merged["candidates"][0]["content"]["parts"]
    assert len(parts) == 2
    assert parts[0] == {"thought": True, "text": "Step 1: tap center"}
    assert parts[1]["functionCall"]["name"] == "tap"
    assert parts[1]["thoughtSignature"] == "SIG_XYZ"
    assert merged["candidates"][0]["finishReason"] == "STOP"
    assert merged["usageMetadata"]["promptTokenCount"] == 120
    assert merged["usageMetadata"]["thoughtsTokenCount"] == 70

    # Verify streaming client resets session after ReadTimeout and succeeds on retry
    class DummyTokenMgr:
        def get_token(self) -> str:
            return "tok"

    cli = VertexGemini4Client(project="p", token_manager=DummyTokenMgr(), timeout_s=30.0, stream=True)  # type: ignore[arg-type]
    assert cli.url.endswith(":streamGenerateContent?alt=sse")

    created_sessions: list[Any] = []
    closed_count = 0

    class FakeResp:
        status_code = 200

        def iter_lines(self, decode_unicode: bool = False):
            # Yield raw UTF-8 bytes with Chinese & German umlauts to guard against requests' ISO-8859-1 default
            yield (
                'data: {"candidates":[{"content":{"role":"model","parts":['
                '{"functionCall":{"name":"type_text","args":{"text":"临时纹身 Schönberg"}},"thoughtSignature":"S1"}'
                ']}}]}'
            ).encode("utf-8")
            yield (
                'data: {"candidates":[{"content":{"role":"model","parts":[{"text":""}]},"finishReason":"STOP"}],'
                '"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":5,"thoughtsTokenCount":3}}'
            ).encode("utf-8")

        def close(self) -> None:
            pass

    class FakeSession:
        def __init__(self, idx: int) -> None:
            self.idx = idx

        def post(self, *args: Any, **kwargs: Any) -> Any:
            assert kwargs["stream"] is True
            if self.idx == 0:
                raise requests.ReadTimeout("simulated stall")
            return FakeResp()

        def close(self) -> None:
            nonlocal closed_count
            closed_count += 1

    def fake_session() -> Any:
        s = getattr(cli._local, "session", None)
        if s is None:
            s = FakeSession(len(created_sessions))
            created_sessions.append(s)
            cli._local.session = s
        return s

    cli._session = fake_session  # type: ignore[method-assign]
    res = cli.generate(contents=[{"role": "user", "parts": [{"text": "hi"}]}], tools=[], system_instruction="sys", max_attempts=3)
    assert res["ok"] is True
    assert res["attempts"] == 2
    assert closed_count == 1
    assert len(created_sessions) == 2
    assert res["data"]["candidates"][0]["content"]["parts"][0]["thoughtSignature"] == "S1"
    assert res["data"]["candidates"][0]["content"]["parts"][0]["functionCall"]["args"]["text"] == "临时纹身 Schönberg"
