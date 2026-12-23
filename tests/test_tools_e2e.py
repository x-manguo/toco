"""End-to-end tool tests on TocoRuntime using FakeDeviceDriver and FakeDecisionClient."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image

from toco.config import TocoSettings
from toco.core.types import A3Spec, DeviceCapability, DeviceIdentity, Locator
from toco.devices.base import DeviceDriver
from toco.runtime.controller import TocoRuntime


class FakeDeviceDriver(DeviceDriver):
    def __init__(self, *, change_screen_on_action: bool = True):
        self.change_screen_on_action = change_screen_on_action
        self.frame_idx = 0
        self.taps: list[tuple[int, int]] = []
        self.long_presses: list[tuple[int, int, int]] = []
        self.swipes: list[tuple[int, int, int, int, int]] = []
        self.keys: list[str] = []
        self.clipboard_history: list[str] = []
        self.paste_count = 0
        self.clear_count = 0

    def identity(self) -> DeviceIdentity:
        return DeviceIdentity(
            driver="fake",
            serial="fake-pixel-8a",
            model="Pixel 8a",
            logical_display_id="0",
            physical_display_id="999",
            screen_width=1080,
            screen_height=2400,
            capabilities=[
                DeviceCapability.SCREENSHOT,
                DeviceCapability.TAP,
                DeviceCapability.LONG_PRESS,
                DeviceCapability.SWIPE,
                DeviceCapability.PRESS_KEY,
                DeviceCapability.PASTE,
                DeviceCapability.CLIPBOARD_BRIDGE,
                DeviceCapability.FOREGROUND_APP,
            ],
        )

    def screenshot(self) -> Image.Image:
        c = (30 + (self.frame_idx * 40) % 200, 60, 120)
        return Image.new("RGB", (1080, 2400), c)

    def foreground_app(self) -> dict[str, str | None]:
        return {"package": "com.android.settings", "activity": ".Settings", "display_id": "0"}

    def tap(self, x_px: int, y_px: int) -> None:
        self.taps.append((x_px, y_px))
        if self.change_screen_on_action:
            self.frame_idx += 1

    def long_press(self, x_px: int, y_px: int, duration_ms: int = 800) -> None:
        self.long_presses.append((x_px, y_px, duration_ms))
        if self.change_screen_on_action:
            self.frame_idx += 1

    def swipe(self, x1_px: int, y1_px: int, x2_px: int, y2_px: int, duration_ms: int = 350) -> None:
        self.swipes.append((x1_px, y1_px, x2_px, y2_px, duration_ms))
        if self.change_screen_on_action:
            self.frame_idx += 1

    def press_key(self, key: str) -> None:
        self.keys.append(key)
        if self.change_screen_on_action:
            self.frame_idx += 1

    def paste(self) -> None:
        self.paste_count += 1
        if self.change_screen_on_action:
            self.frame_idx += 1

    def select_all_and_delete(self) -> None:
        self.clear_count += 1

    def set_clipboard(self, text: str) -> dict[str, Any]:
        self.clipboard_history.append(text)
        return {"ok": True, "request_id": "fake-req", "length": len(text)}

    def check_health(self) -> dict[str, Any]:
        return {"driver": "fake", "adb_ok": True, "ok": True, "identity": self.identity().model_dump()}


class AlwaysCenterDecisionClient:
    def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        qs = payload["questions"]
        if "col" in qs and len(qs["col"]["criteria"]) == 6:  # Stage 1 5x11
            return {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 20.0,
                "response": {
                    "usage": {"total_input_tokens": 500},
                    "answers": {
                        "visible": {"noul": 0.95, "confidence": 0.95},
                        "col": {"choice": "c3", "probabilities": {"c3": 0.95, "none": 0.01}},
                        "row": {"choice": "r6", "probabilities": {"r6": 0.95, "none": 0.01}},
                    },
                },
            }
        return {
            "api_ok": True,
            "http_status": 200,
            "latency_ms": 25.0,
            "response": {
                "usage": {"total_input_tokens": 900},
                "answers": {
                    "visible": {"noul": 0.95, "confidence": 0.95},
                    "col": {"choice": "c4", "probabilities": {"c4": 0.95, "none": 0.01}},
                    "row": {"choice": "r4", "probabilities": {"r4": 0.95, "none": 0.01}},
                },
            },
        }

    def health_probe(self) -> dict[str, Any]:
        return {"ok": True}


def test_full_action_and_readonly_workflow(tmp_path: Path):
    driver = FakeDeviceDriver(change_screen_on_action=True)
    settings = TocoSettings(
        data_dir=tmp_path / "data",
        allow_sibling_dev_fallbacks=False,
    )
    rt = TocoRuntime(settings, driver=driver, decision_client=AlwaysCenterDecisionClient(), session_title="e2e")
    try:
        # 1. observe + crop_zoom + locate (no tap!)
        obs = rt.readonly.observe()
        assert obs.ok and obs.screenshot_id
        assert len(driver.taps) == 0

        zoom = rt.readonly.crop_zoom([100, 100, 500, 500])
        assert zoom.ok and zoom.screenshot_id

        loc = rt.readonly.locate(
            Locator(kind="vision", a3=A3Spec(visual_appearance="搜索框", relative_anchor="顶部中央"))
        )
        assert loc.ok and loc.data["found"] is True
        assert len(driver.taps) == 0

        # 2. tap via A3 + tap via coord + long_press + swipe
        t1 = rt.actions.tap(
            Locator(kind="vision", a3=A3Spec(visual_appearance="网络和互联网", relative_anchor="设置首页顶部")),
            wait_after_s=0.0,
        )
        assert t1.ok and t1.data["visual_delta"]["screen_changed"] is True
        assert len(driver.taps) == 1

        t2 = rt.actions.tap(Locator(kind="coord", x=250, y=500), wait_after_s=0.0)
        assert t2.ok and t2.data["locator_backend"] == "coord"
        assert driver.taps[-1] == (270, 1200)

        lp = rt.actions.long_press(Locator(kind="coord", x=500, y=500), duration_ms=900, wait_after_s=0.0)
        assert lp.ok and len(driver.long_presses) == 1

        sw = rt.actions.swipe(direction="up", distance=0.5, wait_after_s=0.0)
        assert sw.ok and len(driver.swipes) == 1

        # 3. type_text explicit method switch:
        #    - clipboard / gboard_chip uses pure touch tap on Gboard suggestion chip
        #    - clipboard_ctrl_v uses Ctrl+V paste
        #    - typing cleanly returns not_implemented
        taps_before = len(driver.taps)
        tp_gboard = rt.actions.type_text(
            "你好 Toco 🙂",
            method="clipboard",
            clear_first=True,
            press_enter=True,
            wait_after_s=0.0,
        )
        assert tp_gboard.ok and tp_gboard.data["method"] == "gboard_chip"
        assert driver.clipboard_history == ["你好 Toco 🙂"]
        assert len(driver.taps) == taps_before + 1
        assert driver.clear_count == 1 and driver.paste_count == 0 and "enter" in driver.keys

        tp_ctrlv = rt.actions.type_text(
            "CtrlV payload",
            method="clipboard_ctrl_v",
            wait_after_s=0.0,
        )
        assert tp_ctrlv.ok and tp_ctrlv.data["method"] == "clipboard_ctrl_v"
        assert driver.paste_count == 1

        tp_typing = rt.actions.type_text("abc", method="typing", wait_after_s=0.0)
        assert tp_typing.ok is False and tp_typing.status == "not_implemented"

        # 4. need_human pauses TaskState -> observe re-syncs back to active
        nh = rt.actions.need_human("需要短信验证码", "请手动输入 6 位验证码", category="otp")
        assert nh.ok and nh.status == "need_human"
        assert rt.store.get_task_state(rt.session_id).status == "waiting_human"

        obs2 = rt.readonly.observe()
        assert obs2.ok
        assert rt.store.get_task_state(rt.session_id).status == "active"

        # 5. roadbook, note, build_collage, progressive inspect_run + view_image
        rb_list = rt.readonly.read_roadbook()
        assert rb_list.ok and "android_common" in rb_list.data["roadbooks"]["shipped"]
        rb = rt.readonly.read_roadbook("android_common")
        assert rb.ok and "A3" in rb.data["content"]

        rt.readonly.note("set_goal", content="打开设置并检查网络")
        rt.readonly.note("append", content="已进入网络页面")
        note_res = rt.readonly.note("read")
        assert note_res.data["goal"] == "打开设置并检查网络" and len(note_res.data["notes"]) == 2

        col = rt.readonly.build_collage([obs.screenshot_id, t1.screenshot_id], labels=["1. Start", "2. After Tap"])
        assert col.ok and col.screenshot_id

        tree = rt.readonly.inspect_run("latest", mode="children")
        assert tree.ok and len(tree.data["children"]) >= 8
        tap_detail = rt.readonly.inspect_run(t1.run_id, mode="detail")
        assert tap_detail.ok and "crosshair_preview_id" in tap_detail.data["artifacts"]

        img_view = rt.readonly.view_image(tap_detail.data["artifacts"]["crosshair_preview_id"])
        assert img_view.ok and img_view.screenshot_id == tap_detail.data["artifacts"]["crosshair_preview_id"]
    finally:
        rt.close()


def test_loop_warning_and_budget_guard(tmp_path: Path):
    driver = FakeDeviceDriver(change_screen_on_action=False)  # Screen never changes
    settings = TocoSettings(
        data_dir=tmp_path / "data",
        max_session_steps=4,
        loop_repeat_threshold=3,
        allow_sibling_dev_fallbacks=False,
    )
    rt = TocoRuntime(settings, driver=driver, decision_client=AlwaysCenterDecisionClient(), session_title="guards")
    try:
        r1 = rt.actions.tap(Locator(kind="coord", x=500, y=500), wait_after_s=0.0)
        r2 = rt.actions.tap(Locator(kind="coord", x=500, y=500), wait_after_s=0.0)
        r3 = rt.actions.tap(Locator(kind="coord", x=500, y=500), wait_after_s=0.0)
        assert "loop_warning" not in r1.data and "loop_warning" not in r2.data
        assert "loop_warning" in r3.data
        assert r3.data["loop_warning"]["repeated_count"] == 3

        # 4th tool call hits max_session_steps=4 (1..3 done, wait: start_run inserts tool before check -> count=4 >= 4!)
        r4 = rt.actions.tap(Locator(kind="coord", x=500, y=500), wait_after_s=0.0)
        assert r4.ok is False and r4.status == "blocked" and r4.error_code == "budget_exceeded"
    finally:
        rt.close()


def test_write_and_read_roadbook_lifecycle(tmp_path: Path):
    kb_dir = tmp_path / "kb"
    settings = TocoSettings(
        data_dir=tmp_path / "data",
        knowledge_base_dir=kb_dir,
        allow_sibling_dev_fallbacks=False,
    )
    rt = TocoRuntime(
        settings,
        driver=FakeDeviceDriver(),
        decision_client=AlwaysCenterDecisionClient(),
        session_title="roadbook_rw",
    )
    try:
        # 1. Draft into pending tier
        w_pending = rt.readonly.write_roadbook(
            "demo_app",
            "# Demo App 操作路书\n\n## 页面与控件胖目录树\n- [分页] 首页",
            tier="pending",
        )
        assert w_pending.ok is True and w_pending.data["tier"] == "pending" and w_pending.data["created"] is True

        r_pending = rt.readonly.read_roadbook("demo_app", tier="pending")
        assert r_pending.ok is True and "胖目录树" in r_pending.data["content"]

        # 2. Promote/publish into local tier and confirm `auto` prefers local over pending
        w_local = rt.readonly.write_roadbook(
            "demo_app.md",
            "# Demo App 操作路书（已审核）\n\n## 页面与控件胖目录树\n- [分页] 首页\n  - [按钮] 星标",
            tier="local",
        )
        assert w_local.ok is True and w_local.data["name"] == "demo_app" and w_local.data["tier"] == "local"

        r_auto = rt.readonly.read_roadbook("demo_app")
        assert r_auto.ok is True and r_auto.data["tier"] == "local" and "已审核" in r_auto.data["content"]

        # 3. Overwrite updates cleanly
        w_upd = rt.readonly.write_roadbook("demo_app", "# Demo App v2\nupdated", tier="local")
        assert w_upd.ok is True and w_upd.data["created"] is False
        assert "v2" in rt.readonly.read_roadbook("demo_app").data["content"]

        # 4. Security & validation checks: block shipped tier, traversal, and empty content
        bad_tier = rt.readonly.write_roadbook("demo_app", "# hi", tier="shipped")  # type: ignore[arg-type]
        assert bad_tier.ok is False and bad_tier.error_code == "validation_error"

        for bad_name in ("", "../escape", "a/b", ".hidden", "bad:name"):
            res = rt.readonly.write_roadbook(bad_name, "# hi", tier="local")
            assert res.ok is False and res.error_code == "validation_error"

        bad_empty = rt.readonly.write_roadbook("demo_app", "   \n  ", tier="local")
        assert bad_empty.ok is False and bad_empty.error_code == "validation_error"

        # 5. Explorer subagent markdown exists in plugin directory with expected frontmatter
        explorer_md = Path(__file__).resolve().parents[1] / ".agents/plugins/toco/agents/toco-explorer.md"
        assert explorer_md.is_file()
        txt = explorer_md.read_text(encoding="utf-8")
        assert "name: toco-explorer" in txt and "subagent: true" in txt
    finally:
        rt.close()

    # max_session_steps=0 disables the hard step cap for long-lived MCP sessions
    rt_unbounded = TocoRuntime(
        TocoSettings(
            data_dir=tmp_path / "data_unbounded",
            max_session_steps=0,
            max_session_cost_usd=0.0,
            allow_sibling_dev_fallbacks=False,
        ),
        driver=FakeDeviceDriver(change_screen_on_action=True),
        decision_client=AlwaysCenterDecisionClient(),
        session_title="unbounded",
    )
    try:
        for _ in range(6):
            res = rt_unbounded.actions.tap(Locator(kind="coord", x=500, y=500), wait_after_s=0.0)
            assert res.ok is True
    finally:
        rt_unbounded.close()


def test_recent_frame_reuse_eliminates_redundant_screenshots_and_honors_fresh_capture(tmp_path: Path):
    class CountingFakeDriver(FakeDeviceDriver):
        def __init__(self):
            super().__init__(change_screen_on_action=True)
            self.screenshot_count = 0

        def screenshot(self) -> Image.Image:
            self.screenshot_count += 1
            return super().screenshot()

    # 1. With recent_frame_ttl_ms=1500: observe (1) -> tap (after=2, before reused!) -> tap (after=3, before reused!) -> swipe (after=4, before reused!)
    drv = CountingFakeDriver()
    settings = TocoSettings(data_dir=tmp_path / "data_reuse", recent_frame_ttl_ms=1500, allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(settings, driver=drv, decision_client=AlwaysCenterDecisionClient(), session_title="reuse_on")
    try:
        rt.readonly.observe()
        assert drv.screenshot_count == 1
        t1 = rt.actions.tap(Locator(kind="coord", x=500, y=500), wait_after_s=0.0)
        assert t1.ok and t1.data["timings_ms"]["before_reused"] is True and t1.data["timings_ms"]["before_capture_ms"] == 0.0
        assert drv.screenshot_count == 2  # Only after_tap captured!

        t2 = rt.actions.tap(Locator(kind="coord", x=500, y=500), wait_after_s=0.0)
        assert t2.ok and t2.data["timings_ms"]["before_reused"] is True
        assert drv.screenshot_count == 3

        s1 = rt.actions.swipe(direction="up", wait_after_s=0.0)
        assert s1.ok and s1.data["timings_ms"]["before_reused"] is True
        assert drv.screenshot_count == 4

        # Explicit fresh_capture=True MUST bypass cache and capture both before & after (+2)
        t3 = rt.actions.tap(Locator(kind="coord", x=500, y=500), wait_after_s=0.0, fresh_capture=True)
        assert t3.ok and t3.data["timings_ms"]["before_reused"] is False
        assert drv.screenshot_count == 6

        # Observe always forces a live capture (+1)
        rt.readonly.observe()
        assert drv.screenshot_count == 7
    finally:
        rt.close()

    # 2. With recent_frame_ttl_ms=0 (disabled): observe (1) + tap (before+after=3) + tap (before+after=5)
    drv_off = CountingFakeDriver()
    settings_off = TocoSettings(data_dir=tmp_path / "data_off", recent_frame_ttl_ms=0, allow_sibling_dev_fallbacks=False)
    rt_off = TocoRuntime(settings_off, driver=drv_off, decision_client=AlwaysCenterDecisionClient(), session_title="reuse_off")
    try:
        rt_off.readonly.observe()
        t_off = rt_off.actions.tap(Locator(kind="coord", x=500, y=500), wait_after_s=0.0)
        assert t_off.data["timings_ms"]["before_reused"] is False
        assert drv_off.screenshot_count == 3
    finally:
        rt_off.close()
