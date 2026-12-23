"""Dedicated unit tests for Gboard clipboard suggestion-chip input and Ctrl+V strategy."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from tests.test_tools_e2e import AlwaysCenterDecisionClient, FakeDeviceDriver
from toco.config import TocoSettings
from toco.runtime.controller import TocoRuntime
from toco.tools.text_input import (
    GboardChipStrategy,
    TextInputContext,
    find_clipboard_diff_candidate,
    format_gboard_chip_preview,
    is_valid_gboard_chip_point,
)


class ScriptedChipDecisionClient:
    """Returns scripted stage1/stage2 answers across multiple locate attempts."""

    def __init__(self, script: list[dict[str, Any]]):
        self.script = list(script)
        self.calls = 0

    def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        return self.script.pop(0)

    def health_probe(self) -> dict[str, Any]:
        return {"ok": True}


def test_gboard_preview_formatting_and_toolbar_zone_guard():
    assert format_gboard_chip_preview("Hello World 123456") == "Hello World "
    assert format_gboard_chip_preview("\n\n第一行很长的文本内容测试\n第二行") == "第一行很长的文本内容测试"
    assert format_gboard_chip_preview("emoji🙂 + café") == "emoji🙂 + caf"
    assert format_gboard_chip_preview("   ") == ""

    # Centered Gboard toolbar pill (e.g. norm [500, 625]) is valid
    assert is_valid_gboard_chip_point([500.0, 625.0]) is True
    assert is_valid_gboard_chip_point([320.0, 610.0]) is True

    # Android 17 far-left floating clipboard bubble (~norm [95, 565]) MUST be rejected!
    assert is_valid_gboard_chip_point([95.0, 565.0]) is False
    # Top app chrome / search bar MUST be rejected!
    assert is_valid_gboard_chip_point([500.0, 120.0]) is False
    assert is_valid_gboard_chip_point(None) is False


def test_gboard_chip_happy_path_uses_pure_touch_not_ctrl_v(tmp_path: Path):
    driver = FakeDeviceDriver()
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=driver,
        decision_client=AlwaysCenterDecisionClient(),
        session_title="gboard_happy",
    )
    # Zero sleep for fast deterministic unit test
    rt.text_inputs.register("gboard_chip", GboardChipStrategy(refresh_wait_s=0.0, retry_wait_s=0.0))
    try:
        res = rt.actions.type_text(
            "你好 Gboard 🙂\n第二行",
            method="gboard_chip",
            clear_first=True,
            press_enter=True,
            wait_after_s=0.0,
        )
        assert res.ok is True
        assert res.data["method"] == "gboard_chip"
        assert res.data["preview"] == "你好 Gboard 🙂"
        assert driver.clipboard_history == ["你好 Gboard 🙂\n第二行"]
        # Pure touch tap on Gboard suggestion pill — ZERO Ctrl+V paste calls!
        assert len(driver.taps) == 1
        assert driver.paste_count == 0
        assert driver.clear_count == 1
        assert "enter" in driver.keys
    finally:
        rt.close()


def test_gboard_chip_retries_once_on_slow_refresh(tmp_path: Path):
    # Attempt 1: S1 abstains (Gboard hasn't painted pill yet)
    # Attempt 2: S1 + S2 hit centered Gboard pill (c3, r7 => norm ~[500, 590])
    client = ScriptedChipDecisionClient(
        [
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 15.0,
                "response": {
                    "usage": {"total_input_tokens": 400},
                    "answers": {
                        "visible": {"noul": 0.05, "confidence": 0.92},
                        "col": {"choice": "none", "probabilities": {"none": 0.95}},
                        "row": {"choice": "none", "probabilities": {"none": 0.95}},
                    },
                },
            },
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 15.0,
                "response": {
                    "usage": {"total_input_tokens": 400},
                    "answers": {
                        "visible": {"noul": 0.95, "confidence": 0.95},
                        "col": {"choice": "c3", "probabilities": {"c3": 0.94, "none": 0.01}},
                        "row": {"choice": "r7", "probabilities": {"r7": 0.94, "none": 0.01}},
                    },
                },
            },
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 18.0,
                "response": {
                    "usage": {"total_input_tokens": 700},
                    "answers": {
                        "visible": {"noul": 0.96, "confidence": 0.96},
                        "col": {"choice": "c4", "probabilities": {"c4": 0.95, "none": 0.01}},
                        "row": {"choice": "r4", "probabilities": {"r4": 0.95, "none": 0.01}},
                    },
                },
            },
        ]
    )
    driver = FakeDeviceDriver()
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(settings, driver=driver, decision_client=client, session_title="gboard_retry")
    rt.text_inputs.register("gboard_chip", GboardChipStrategy(refresh_wait_s=0.0, retry_wait_s=0.0, max_locate_attempts=2))
    try:
        res = rt.actions.type_text("CLIP-RETRY", method="gboard_chip", wait_after_s=0.0)
        assert res.ok is True
        assert len(res.data["locate_attempts"]) == 2
        assert res.data["locate_attempts"][0]["found"] is False
        assert res.data["locate_attempts"][1]["found"] is True
        assert len(driver.taps) == 1
        assert driver.paste_count == 0
    finally:
        rt.close()


def test_gboard_chip_rejects_far_left_system_bubble_without_silent_fallback(tmp_path: Path):
    # Model erroneously returns far-left c1 (norm x ~ 80) -> MUST be rejected, never tapped, never silently switched to ctrl_v
    left_bubble_pair = [
        {
            "api_ok": True,
            "http_status": 200,
            "latency_ms": 15.0,
            "response": {
                "usage": {"total_input_tokens": 400},
                "answers": {
                    "visible": {"noul": 0.90, "confidence": 0.90},
                    "col": {"choice": "c1", "probabilities": {"c1": 0.95, "none": 0.01}},
                    "row": {"choice": "r7", "probabilities": {"r7": 0.95, "none": 0.01}},
                },
            },
        },
        {
            "api_ok": True,
            "http_status": 200,
            "latency_ms": 15.0,
            "response": {
                "usage": {"total_input_tokens": 600},
                "answers": {
                    "visible": {"noul": 0.90, "confidence": 0.90},
                    "col": {"choice": "c2", "probabilities": {"c2": 0.95, "none": 0.01}},
                    "row": {"choice": "r4", "probabilities": {"r4": 0.95, "none": 0.01}},
                },
            },
        },
    ]
    client = ScriptedChipDecisionClient(left_bubble_pair)
    driver = FakeDeviceDriver()
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(settings, driver=driver, decision_client=client, session_title="gboard_guard")
    rt.text_inputs.register("gboard_chip", GboardChipStrategy(refresh_wait_s=0.0, retry_wait_s=0.0, max_locate_attempts=1))
    try:
        res = rt.actions.type_text("test", method="gboard_chip", wait_after_s=0.0)
        assert res.ok is False
        assert res.status == "not_found"
        assert res.error_code == "clipboard_chip_not_found"
        assert len(driver.taps) == 0
        assert driver.paste_count == 0
    finally:
        rt.close()


def test_find_clipboard_diff_candidate_handles_arbitrary_keyboard_heights_and_guards():
    # Base keyboard frame (486x1080)
    before = Image.new("RGB", (486, 1080), (24, 26, 30))

    # 1. Identical frames -> None
    assert find_clipboard_diff_candidate(before, before.copy()) is None

    # 2. Pill pops at a higher keyboard (e.g., 5-row keyboard with number row -> y_norm ~ 560)
    after_high = before.copy()
    ImageDraw.Draw(after_high).rounded_rectangle((150, 585, 340, 625), radius=14, fill=(75, 82, 96))
    cand_high = find_clipboard_diff_candidate(before, after_high)
    assert cand_high is not None
    assert 480.0 <= cand_high[0] <= 530.0 and 545.0 <= cand_high[1] <= 575.0

    # 3. Pill pops at a lower keyboard (e.g., compact/landscape-like height -> y_norm ~ 710)
    after_low = before.copy()
    ImageDraw.Draw(after_low).rounded_rectangle((170, 748, 320, 788), radius=14, fill=(75, 82, 96))
    cand_low = find_clipboard_diff_candidate(before, after_low)
    assert cand_low is not None
    assert 480.0 <= cand_low[0] <= 530.0 and 695.0 <= cand_low[1] <= 725.0

    # 4. ONLY Android far-left floating clipboard bubble (x < 180 norm) changed -> MUST return None!
    after_left_only = before.copy()
    ImageDraw.Draw(after_left_only).rounded_rectangle((10, 580, 75, 640), radius=12, fill=(180, 170, 210))
    assert find_clipboard_diff_candidate(before, after_left_only) is None

    # 5. Full-screen transition / keyboard pop animation (>28% ROI changed) -> MUST return None!
    after_full = Image.new("RGB", (486, 1080), (220, 220, 225))
    assert find_clipboard_diff_candidate(before, after_full) is None


def test_gboard_chip_tier1_cache_hit_and_height_change_fallback(tmp_path: Path):
    # Call 1 (cold start, Tier 3): S1 + S2 locate pill -> caches anchor
    # Call 2 (warm cache, Tier 1): single `answer` noul=0.94 -> hits immediately in 1 API call!
    # Call 3 (keyboard height shifted, Tier 1 misses noul=0.12 -> Tier 2 diff hits noul=0.91 -> updates cache!)
    client = ScriptedChipDecisionClient(
        [
            # Call 1: Tier 3 S1 + S2
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 15.0,
                "response": {
                    "usage": {"total_input_tokens": 400},
                    "answers": {
                        "visible": {"noul": 0.95, "confidence": 0.95},
                        "col": {"choice": "c3", "probabilities": {"c3": 0.95, "none": 0.01}},
                        "row": {"choice": "r7", "probabilities": {"r7": 0.95, "none": 0.01}},
                    },
                },
            },
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 15.0,
                "response": {
                    "usage": {"total_input_tokens": 600},
                    "answers": {
                        "visible": {"noul": 0.95, "confidence": 0.95},
                        "col": {"choice": "c4", "probabilities": {"c4": 0.95, "none": 0.01}},
                        "row": {"choice": "r4", "probabilities": {"r4": 0.95, "none": 0.01}},
                    },
                },
            },
            # Call 2: Tier 1 single fast verify PASS
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 10.0,
                "response": {
                    "usage": {"total_input_tokens": 220},
                    "answers": {"answer": {"noul": 0.94, "confidence": 0.94}},
                },
            },
            # Call 3: Tier 1 fast verify MISS (keyboard moved!), then Tier 2 diff fast verify PASS!
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 10.0,
                "response": {
                    "usage": {"total_input_tokens": 220},
                    "answers": {"answer": {"noul": 0.12, "confidence": 0.91}},
                },
            },
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 10.0,
                "response": {
                    "usage": {"total_input_tokens": 220},
                    "answers": {"answer": {"noul": 0.91, "confidence": 0.91}},
                },
            },
        ]
    )

    class DynamicKeyboardDriver(FakeDeviceDriver):
        def __init__(self) -> None:
            super().__init__()
            self.custom_frames: list[Image.Image] = []

        def screenshot(self) -> Image.Image:
            if self.custom_frames:
                return self.custom_frames.pop(0)
            return Image.new("RGB", (486, 1080), (24, 26, 30))

    driver = DynamicKeyboardDriver()
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(settings, driver=driver, decision_client=client, session_title="gboard_3tier")
    strat = GboardChipStrategy(refresh_wait_s=0.0, retry_wait_s=0.0, max_locate_attempts=1)
    rt.text_inputs.register("gboard_chip", strat)
    try:
        # 1) Cold start -> Tier 3 (2 calls)
        r1 = rt.actions.type_text("first-msg", method="gboard_chip", wait_after_s=0.0)
        assert r1.ok and r1.data["strategy_tier"] == "full_locate_fallback"
        assert client.calls == 2
        cached1 = strat.get_cached_anchor("portrait")
        assert cached1 is not None

        # 2) Second input -> Tier 1 hot anchor hit (only +1 call!)
        r2 = rt.actions.type_text("second-msg", method="gboard_chip", wait_after_s=0.0)
        assert r2.ok and r2.data["strategy_tier"] == "cached_anchor_verify"
        assert client.calls == 3

        # 3) Third input with keyboard shifted higher (new pill painted at y ~ 500 norm)
        base = Image.new("RGB", (486, 1080), (24, 26, 30))
        shifted = base.copy()
        ImageDraw.Draw(shifted).rounded_rectangle((160, 520, 330, 560), radius=12, fill=(90, 100, 120))
        # Invalidate frame cache so pre_clipboard_frame captures `base`, then post-refresh captures `shifted`
        rt.frame_cache.invalidate()
        driver.custom_frames = [base, shifted, shifted]
        r3 = rt.actions.type_text("third-msg", method="gboard_chip", wait_after_s=0.0)
        assert r3.ok and r3.data["strategy_tier"] == "clipboard_diff_verify"
        assert client.calls == 5
        # Anchor cache automatically updated to new keyboard height!
        cached3 = strat.get_cached_anchor("portrait")
        assert cached3 is not None and abs(cached3[1] - 500.0) < 15.0
    finally:
        rt.close()
