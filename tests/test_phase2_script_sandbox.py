"""Phase 2 v5.2 isolated Python RPC orchestration sandbox unit tests."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw
import pytest

from toco.core.types import DeviceIdentity, NotImplementedStrategyError
from toco.devices.base import DeviceDriver, DeviceGate
from toco.storage.db import RunStore
from toco.storage.media import MediaStore
from toco.tools.recorder import RunRecorder
from toco.tools.script_sandbox import (
    SCRIPT_PROFILES,
    ScriptOrchestrator,
    validate_script_ast,
)


def _make_page(seed: int, *, w: int = 360, h: int = 720, banner: tuple[int, int, int] = (240, 240, 240)) -> Image.Image:
    rng = np.random.default_rng(seed)
    arr = np.full((h, w, 3), 255, dtype=np.uint8)
    arr[:70, :, :] = banner
    for y in range(90, h - 50, 32):
        arr[y : y + 18, 25 : w - 25, :] = rng.integers(25, 220, size=(3,), dtype=np.uint8)
    return Image.fromarray(arr, mode="RGB")


class _MockDriver(DeviceDriver):
    def __init__(self, frames: list[Image.Image] | None = None):
        self.frames = frames or [_make_page(i) for i in range(1, 30)]
        self.idx = 0
        self.log: list[str] = []

    def identity(self) -> DeviceIdentity:
        return DeviceIdentity(
            driver="adb", serial="mock", model="Pixel_8a", manufacturer="Google",
            android_version="15", logical_display_id="0", physical_display_id="0",
            screen_width=360, screen_height=720, capabilities=[],
        )

    def screenshot(self) -> Image.Image:
        return self.frames[min(self.idx, len(self.frames) - 1)].copy()

    def foreground_app(self) -> dict[str, str | None]:
        return {"package": "com.example.shopdemo", "activity": ".Main", "window": None}

    def tap(self, x_px: int, y_px: int) -> None:
        self.log.append(f"tap({x_px},{y_px})")
        self.idx += 1

    def long_press(self, x_px: int, y_px: int, duration_ms: int = 800) -> None:
        self.log.append(f"long_press({x_px},{y_px},{duration_ms})")
        self.idx += 1

    def swipe(self, x1_px: int, y1_px: int, x2_px: int, y2_px: int, duration_ms: int = 350) -> None:
        self.log.append(f"swipe({x1_px},{y1_px}->{x2_px},{y2_px},{duration_ms})")
        self.idx += 1

    def press_key(self, key: str) -> None:
        self.log.append(f"key({key})")
        self.idx += 1

    def paste(self) -> None:
        self.log.append("paste()")

    def select_all_and_delete(self) -> None:
        self.log.append("clear()")

    def set_clipboard(self, text: str) -> dict[str, Any]:
        self.log.append(f"clip({text})")
        return {"ok": True}

    def check_health(self) -> dict[str, Any]:
        return {"ok": True}


class _StubDecision:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(payload)
        return {
            "api_ok": True,
            "http_status": 200,
            "latency_ms": 8.0,
            "response": {"answers": self.handler(payload, len(self.calls)), "usage": {"total_input_tokens": 400}},
        }

    def health_probe(self) -> dict[str, Any]:
        return {"ok": True}


def _make_orch(tmp_path: Path, driver: _MockDriver, dec_handler, *, ocr_runner=None, on_action_hook=None) -> ScriptOrchestrator:
    db = RunStore(tmp_path / "toco.db")
    sess_id, root_id = db.create_session("test_p2")
    media = MediaStore(tmp_path / "media")
    rec = RunRecorder(db, sess_id, root_id)
    gate = DeviceGate(tmp_path / "dev.lock")
    return ScriptOrchestrator(
        driver=driver,
        gate=gate,
        decision_client=_StubDecision(dec_handler),
        media=media,
        recorder=rec,
        ocr_runner=ocr_runner,
        on_action_hook=on_action_hook,
    )


def _ok_direct_answers(x_bin: str = "25", y_bin: str = "25", **overrides: Any) -> dict[str, Any]:
    xp = {f"{i:02d}": 0.001 for i in range(50)}
    yp = {f"{i:02d}": 0.001 for i in range(50)}
    xp[x_bin] = 0.92
    yp[y_bin] = 0.92
    base: dict[str, Any] = {
        "target_exist": {"noul": 0.95},
        "target_x": {"choice": x_bin, "confidence": 0.92, "probabilities": xp},
        "target_y": {"choice": y_bin, "confidence": 0.92, "probabilities": yp},
        "popup_present": {"noul": 0.02},
        "popup_kind": {"choice": "none", "confidence": 0.98},
        "precondition_ok": {"noul": 0.95},
        "guard_error_page": {"noul": 0.03},
        "guard_watch_hit": {"noul": 0.02},
    }
    base.update(overrides)
    return base


def test_ast_profile_rules_l3_vs_l2_and_zero_petty_line_limit():
    # Both L3 (full) and L2 (operator) allow 0..1000 normalized xy (unlocked after 3.5-flash-lite 170-target bench)
    ok_l3, err_l3, _ = validate_script_ast('tap(xy=[500, 120], wait="navigate")', SCRIPT_PROFILES["full"])
    assert ok_l3 is True and err_l3 is None

    ok_l2, err_l2, _ = validate_script_ast('tap(xy=[500, 120], wait="navigate")', SCRIPT_PROFILES["operator"])
    assert ok_l2 is True and err_l2 is None

    # L2 still blocks PIL/numpy imports while L3 allows them
    assert validate_script_ast("import numpy as np", SCRIPT_PROFILES["full"])[0] is True
    assert validate_script_ast("import numpy as np", SCRIPT_PROFILES["operator"])[0] is False

    # L2 DOES allow runtime variable `item.xy`
    ok_l2_var, _, _ = validate_script_ast('tap(xy=item.xy, wait="load")', SCRIPT_PROFILES["operator"])
    assert ok_l2_var is True

    # L2 does NOT reject clean 20-line scripts pre-flight (no petty line limit!)
    twenty_lines = "\n".join(["x = 1"] * 20)
    ok_20, _, _ = validate_script_ast(twenty_lines, SCRIPT_PROFILES["operator"])
    assert ok_20 is True

    # Paradigm B continuous touch & dangerous imports blocked in both profiles
    for prof in SCRIPT_PROFILES.values():
        assert validate_script_ast("import os", prof)[0] is False
        assert validate_script_ast("touch_down(100, 200)", prof)[0] is False
        assert validate_script_ast("open('/etc/passwd')", prof)[0] is False


def test_operator_budget_paused_graceful_and_step_ledger_hook(tmp_path: Path):
    drv = _MockDriver()
    hook_calls: list[str] = []
    orch = _make_orch(
        tmp_path,
        drv,
        lambda p, n: _ok_direct_answers(),
        on_action_hook=lambda act, mid, lbl: (hook_calls.append(lbl) or None),
    )
    code = """
for i in range(15):
    swipe("up", wait="instant")
    emit({"step": i})
"""
    res = orch.run_script(code, profile="operator", sleep_fn=lambda _: None)
    assert res["status"] == "budget_paused"
    assert res["reason"] == "action_budget_reached"
    assert res["actions_done"] == 10
    assert len(res["emitted"]) == 10
    assert len(hook_calls) == 10
    assert res["failed_at"]["line"] == 2
    assert 'swipe("up"' in res["failed_at"]["code"]
    # Strict context hygiene: NO cost/token billing keys leaked to LLM!
    assert "cost_usd" not in res
    assert "input_tokens" not in res


def test_popup_ad_autodismiss_and_benefit_and_watch_and_require_halts(tmp_path: Path):
    drv = _MockDriver()

    # 1. Ad popup on call #1 -> auto-closed on call #2 -> original tap succeeds on call #3!
    def ad_then_ok(payload, call_no):
        if call_no == 1:
            return _ok_direct_answers(
                popup_present={"noul": 0.94},
                popup_kind={"choice": "ad_or_noise", "confidence": 0.93},
            )
        return _ok_direct_answers()

    orch = _make_orch(tmp_path, drv, ad_then_ok)
    res_ad = orch.run_script('tap(intent="首页搜索框", wait="instant")\nresult = "done"', sleep_fn=lambda _: None)
    assert res_ad["status"] == "ok"
    assert res_ad["result"] == "done"

    # 2. require= fails on line 3 -> immediate halt, preserves prior emit & stdout, exact line number!
    orch2 = _make_orch(
        tmp_path / "r2",
        _MockDriver(),
        lambda p, n: _ok_direct_answers(precondition_ok={"noul": 0.08}),
    )
    code_req = (
        'print("step1_ok")\n'
        'emit({"partial": 1})\n'
        'tap(exact_text="搜索", intent="搜索按钮", require="搜索框已显示纯牛奶", wait="load")\n'
        'emit({"should_not_run": 2})\n'
    )
    res_req = orch2.run_script(code_req, sleep_fn=lambda _: None)
    assert res_req["status"] == "escalated"
    assert res_req["reason"] == "require_failed"
    assert res_req["failed_at"]["line"] == 3
    assert "require=" in res_req["failed_at"]["code"]
    assert res_req["emitted"] == [{"partial": 1}]
    assert "step1_ok" in res_req["stdout"]

    # 3. Custom free-hitchhike `with guard(watch=...)` triggers escalation!
    orch3 = _make_orch(
        tmp_path / "r3",
        _MockDriver(),
        lambda p, n: _ok_direct_answers(guard_watch_hit={"noul": 0.93}),
    )
    code_watch = (
        'with guard(watch="出现低于30元神价"):\n'
        '    tap(intent="下一页按钮")\n'
    )
    res_w = orch3.run_script(code_watch, sleep_fn=lambda _: None)
    assert res_w["status"] == "escalated"
    assert res_w["reason"] == "guard_watch_hit"
    assert res_w["failed_at"]["line"] == 2


def test_action_error_catchable_but_escalate_uncatchable_by_except_exception(tmp_path: Path):
    # Target not found -> ActionError IS catchable inside try/except ActionError
    orch = _make_orch(
        tmp_path,
        _MockDriver(),
        lambda p, n: _ok_direct_answers(target_exist={"noul": 0.05}),
    )
    code = """
caught = False
try:
    tap(intent="可能不存在的展开按钮")
except ActionError:
    caught = True
try:
    escalate("关键返回失败")
except Exception:
    caught = False  # HostHalt MUST NOT be swallowed by `except Exception`!
result = caught
"""
    res = orch.run_script(code, sleep_fn=lambda _: None)
    assert res["status"] == "escalated"
    assert res["reason"] == "script_escalated"
    assert "关键返回失败" in res["detail"]
    assert res["failed_at"]["line"] == 7
    assert "escalate(" in res["failed_at"]["code"]


def test_full_pipeline_longshot_extract_distill_macros_and_pil(tmp_path: Path):
    # Create smooth scrolling synthetic frames so 8-band stitcher joins cleanly
    tall = _make_page(77, w=300, h=1400)
    frames = [
        tall.crop((0, 0, 300, 600)),
        tall.crop((0, 0, 300, 600)),
        tall.crop((0, 200, 300, 800)),
        tall.crop((0, 400, 300, 1000)),
        tall.crop((0, 400, 300, 1000)),  # unchanged bottom!
        _make_page(88, w=300, h=600),
    ]
    drv = _MockDriver(frames=frames)

    def fake_ocr(paths: list[str]):
        return (
            [
                {
                    "path": p,
                    "width": 300,
                    "height": 600,
                    "blocks": [
                        {"text": "特仑苏纯牛奶16盒", "x0": 0.05, "y0": 0.25, "x1": 0.48, "y1": 0.32},
                        {"text": "¥49.9", "x0": 0.05, "y0": 0.34, "x1": 0.24, "y1": 0.40},
                    ],
                }
                for p in paths
            ],
            5.0,
        )

    def dec_handler(payload, call_no):
        qs = payload["questions"]
        ans = {}
        for qid in qs:
            if qid.startswith("n_") or qid.startswith("e_") or qid.startswith("f_") or qid in ("keep", "ans"):
                ans[qid] = {"noul": 0.92}
        if "target_exist" in qs:
            ans.update(_ok_direct_answers())
        return ans

    orch = _make_orch(tmp_path, drv, dec_handler, ocr_runner=fake_ocr)
    code = """
import time
dedup = ItemDeduper()
f0 = snapshot("list")
# Full profile allows PIL read-only inspection
pil_size = f0.pil().size
items = extract_items(f0, dedup=dedup)
picked = decision_filter(items, "保留纯牛奶")
assert len(picked) == 1
tap(xy=picked[0].xy, wait="instant")
with longshot("detail") as shot:
    for _ in range(3):
        if not swipe("up", speed="slow_stitch", wait="instant").changed:
            break
    # Lazy property works EVEN INSIDE `with` block!
    inner_mid = shot.image.media_id
time.sleep(0.01)
paras = ocr_text(shot.image)
rep = distill([shot.image], "价格和规格")
emit({"item": picked[0].text, "paras": paras, "rep": rep, "pil_size": list(pil_size), "inner_mid": inner_mid})
macros.back_until("列表页", max_backs=2)
result = {"ok": True, "count": len(picked)}
"""
    res = orch.run_script(code, profile="full", sleep_fn=lambda _: None)
    assert res["status"] == "ok", res
    assert res["result"] == {"ok": True, "count": 1}
    assert len(res["emitted"]) == 1
    assert res["emitted"][0]["pil_size"] == [300, 600]
    assert res["emitted"][0]["inner_mid"].startswith("longshot_detail_")
    assert "特仑苏纯牛奶16盒" in " ".join(res["emitted"][0]["paras"])
    assert res["emitted"][0]["rep"]["kept_paragraph_count"] >= 1


def test_pinch_unsupported_on_adb_escalates_cleanly(tmp_path: Path):
    orch = _make_orch(tmp_path, _MockDriver(), lambda p, n: _ok_direct_answers())
    res = orch.run_script('pinch("zoom_in", scale=1.2)', sleep_fn=lambda _: None)
    assert res["status"] == "escalated"
    assert res["reason"] == "capability_unsupported"
    assert res["failed_at"]["line"] == 1


def test_partial_longshot_saved_when_halted_mid_block(tmp_path: Path):
    tall = _make_page(31, w=300, h=1200)
    frames = [
        tall.crop((0, 0, 300, 600)),
        tall.crop((0, 180, 300, 780)),
        tall.crop((0, 360, 300, 960)),
    ]
    orch = _make_orch(tmp_path, _MockDriver(frames=frames), lambda p, n: _ok_direct_answers())
    code = """
with longshot("interrupted") as shot:
    swipe("up", speed="slow_stitch", wait="instant")
    swipe("up", speed="slow_stitch", wait="instant")
    escalate("弹出了福利领券弹窗")
"""
    res = orch.run_script(code, sleep_fn=lambda _: None)
    assert res["status"] == "escalated"
    assert res["partial_longshot_media_id"] is not None
    assert res["partial_longshot_media_id"].startswith("partial_interrupted_")

