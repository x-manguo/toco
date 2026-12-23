"""Comprehensive regression tests for all Round 3 deep-audit P0/P1/P2 fixes."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from PIL import Image, ImageDraw
import pytest

from toco.config import TocoSettings
from toco.core.supervision import SubtaskSupervisor
from toco.core.types import DeviceError, DeviceIdentity
from toco.devices.adb.driver import AdbDriver
from toco.hosts.mcp_server import build_mcp_server
from toco.runtime.controller import TocoRuntime
from toco.storage.media import MediaStore
from toco.tools.extract_items import _blocks_to_paragraphs, decision_ask, extract_items, ocr_text
from toco.tools.roadbook_v2 import RoadbookV2Manager
from toco.tools.script_sandbox import SCRIPT_PROFILES, validate_script_ast
from toco.tools.text_input import GboardChipStrategy, TextInputContext
from toco.tools.wait_settle import compute_swipe_change

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_img(bg=(245, 245, 245), box=None, size=(360, 800)) -> Image.Image:
    im = Image.new("RGB", size, bg)
    if box is not None:
        d = ImageDraw.Draw(im)
        d.rectangle(box, fill=(30, 120, 220))
    return im


class _StubDecision:
    def __init__(self, handler=None):
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(payload)
        ans = self.handler(payload, len(self.calls)) if self.handler else {}
        return {
            "api_ok": True,
            "http_status": 200,
            "latency_ms": 5.0,
            "response": {"answers": ans, "usage": {"total_input_tokens": 120}},
        }

    def health_probe(self) -> dict[str, Any]:
        return {"api_ok": True}


class _ScriptDriver:
    def __init__(self, frames: list[Image.Image], activities: list[tuple[str, str]] | None = None):
        self.frames = frames
        self.activities = activities or [("com.demo.app", ".MainActivity")]
        self.idx = 0
        self.act_idx = 0
        self.screenshot_calls = 0
        self.double_taps: list[tuple[int, int, int]] = []
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int]] = []

    def identity(self) -> DeviceIdentity:
        w, h = self.frames[0].size
        return DeviceIdentity(driver="fake", serial="f0", model="Pixel_8a", screen_width=w, screen_height=h)

    def screenshot(self) -> Image.Image:
        self.screenshot_calls += 1
        return self.frames[min(self.idx, len(self.frames) - 1)].copy()

    def foreground_app(self) -> dict[str, Any]:
        pkg, act = self.activities[min(self.act_idx, len(self.activities) - 1)]
        return {"package": pkg, "activity": act, "display_id": "0"}

    def tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))
        if self.idx + 1 < len(self.frames):
            self.idx += 1
        if self.act_idx + 1 < len(self.activities):
            self.act_idx += 1

    def double_tap(self, x: int, y: int, *, interval_ms: int = 80) -> None:
        self.double_taps.append((x, y, interval_ms))
        self.tap(x, y)

    def long_press(self, x: int, y: int, duration_ms: int = 800) -> None:
        self.tap(x, y)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 350) -> None:
        self.swipes.append((x1, y1, x2, y2))
        if self.idx + 1 < len(self.frames):
            self.idx += 1
        if self.act_idx + 1 < len(self.activities):
            self.act_idx += 1

    def press_key(self, key: str) -> None:
        if self.idx + 1 < len(self.frames):
            self.idx += 1
        if self.act_idx + 1 < len(self.activities):
            self.act_idx += 1

    def set_clipboard(self, text: str) -> dict[str, Any]:
        return {"ok": True}

    def is_ime_visible(self) -> bool | None:
        return False


def test_p0_1_activity_risk_guard_and_see_popup_dismiss(tmp_path: Path):
    im1 = _make_img((245, 245, 245), box=(40, 200, 300, 340))
    im2 = _make_img((255, 255, 255), box=(60, 260, 300, 380))  # white login page (non-FLAG_SECURE)

    # 1a. Transitioning into LoginActivity on swipe halts with safety_redline_activity
    drv = _ScriptDriver(
        [im1, im2],
        activities=[
            ("com.example.marketdemo", ".SearchResultActivity"),
            ("com.example.marketdemo", ".custom.FishUserLoginActivity"),
        ],
    )
    dec = _StubDecision(
        lambda payload, _: {
            "ans": {"noul": 0.96},
            "popup_present": {"noul": 0.95},
            "popup_kind": {"choice": "auth_or_risk", "confidence": 0.97},
        }
    )
    rt = TocoRuntime(
        TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "d1", knowledge_base_dir=tmp_path / "kb1"),
        driver=drv,
        decision_client=dec,
    )
    res = rt.script_runner.run_script('swipe("up", wait="instant")\nswipe("up", wait="instant")', profile="full", sleep_fn=lambda _: None)
    assert res["status"] == "escalated"
    assert res["reason"] == "safety_redline_activity"
    assert len(drv.swipes) == 1  # halted before 2nd swipe!
    rt.close()

    # 1b. see() under guard(popup_benefit="close") auto-dismisses benefit popup and re-evaluates!
    drv2 = _ScriptDriver([im1, im2, im2])
    call_n = {"n": 0}

    def _popup_then_ok(payload, idx):
        call_n["n"] += 1
        qs = payload["questions"]
        if "target_exist" in qs:
            return {
                "target_exist": {"noul": 0.95},
                "target_x": {"choice": "45", "probabilities": {"45": 0.95}},
                "target_y": {"choice": "05", "probabilities": {"05": 0.95}},
            }
        if call_n["n"] == 1:
            return {
                "ans": {"noul": 0.10},
                "popup_present": {"noul": 0.95},
                "popup_kind": {"choice": "valuable_benefit", "confidence": 0.95},
            }
        return {
            "ans": {"noul": 0.92},
            "popup_present": {"noul": 0.05},
            "popup_kind": {"choice": "none", "confidence": 0.96},
        }

    rt2 = TocoRuntime(
        TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "d2", knowledge_base_dir=tmp_path / "kb2"),
        driver=drv2,
        decision_client=_StubDecision(_popup_then_ok),
    )
    code = """
with guard(popup_benefit="close"):
    ok = see("已在首页")
result = ok
"""
    res2 = rt2.script_runner.run_script(code, profile="full", sleep_fn=lambda _: None)
    assert res2["status"] == "ok" and res2["result"] is True
    assert len(drv2.taps) == 1  # clicked popup close button
    rt2.close()


def test_p0_2_stale_initial_img_forces_fresh_capture_for_dynamic_target(tmp_path: Path):
    stale_im = _make_img((100, 100, 100))
    live_im = _make_img((240, 240, 240), box=(80, 120, 280, 180))
    drv = _ScriptDriver([live_im, live_im])
    rt = TocoRuntime(
        TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "data", knowledge_base_dir=tmp_path / "kb"),
        driver=drv,
        decision_client=_StubDecision(),
    )
    rt.script_runner.ocr_runner = lambda ps: (
        [{"path": ps[0], "width": 360, "height": 800, "blocks": [{"text": "搜索", "x0": 0.4, "y0": 0.2, "x1": 0.6, "y1": 0.25}]}],
        1.0,
    )
    # Pass an 18-second stale initial_img -> dynamic exact_text targeting MUST capture a fresh live frame first!
    res = rt.script_runner.run_script(
        'tap(exact_text="搜索", wait="instant")',
        profile="full",
        initial_img=stale_im,
        initial_media_id="old_mid",
        initial_img_ts=time.monotonic() - 18.0,
        sleep_fn=lambda _: None,
    )
    assert res["status"] == "ok", res
    assert drv.screenshot_calls >= 2  # fresh pre_loc capture + post-tap capture
    rt.close()


def test_p0_4_zero_legacy_syntax_in_kb_and_text_input_errors(tmp_path: Path):
    bad_re = re.compile(
        r'method\s*=\s*["\'](?:gboard_chip|clipboard_ctrl_v)["\']|clear(?:_first)?\s*=\s*(?:True|False)|press_key\(\s*["\']ENTER["\']',
        re.IGNORECASE,
    )
    for md in (REPO_ROOT / "knowledge_base").rglob("*.md"):
        txt = md.read_text(encoding="utf-8")
        assert not bad_re.search(txt), f"Legacy v5.2 syntax still in {md}"

    # Verify GboardChipStrategy IME-closed error does NOT mention removed method='clipboard_ctrl_v' or 'Gboard'
    drv = _ScriptDriver([_make_img()])
    media = MediaStore(tmp_path / "m")
    ctx = TextInputContext(driver=drv, locators=object(), media=media)  # type: ignore[arg-type]
    out = GboardChipStrategy().input_text(ctx, "测试")
    assert out.ok is False
    assert "clipboard_ctrl_v" not in out.summary
    assert "gboard" not in out.summary.lower()


def test_p0_5_sandbox_double_tap_interval_ast_return_trailing_expr_swipe_and_adb_retry(tmp_path: Path):
    # 5a. AST rejects top-level return at 0ms with emit/result hint
    ok, err, _ = validate_script_ast('x = 1\nreturn x', SCRIPT_PROFILES["full"])
    assert ok is False and "emit" in (err or "") and "result" in (err or "")
    # Return inside a function is still allowed!
    ok_fn, err_fn, _ = validate_script_ast('def f():\n    return 42\nresult = f()', SCRIPT_PROFILES["full"])
    assert ok_fn is True and err_fn is None

    # 5b. double_tap forwards interval_ms, trailing expression auto-captures, swipe positional string raises TypeError
    im = _make_img((240, 240, 240))
    drv = _ScriptDriver([im, im, im])
    rt = TocoRuntime(
        TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "data", knowledge_base_dir=tmp_path / "kb"),
        driver=drv,
        decision_client=_StubDecision(),
    )
    res_dt = rt.script_runner.run_script(
        'tap(xy=[500, 500], count=2, interval_ms=135, wait="instant")\npages_data = [{"k": 1}, foreground_app()]\npages_data',
        profile="full",
        sleep_fn=lambda _: None,
    )
    assert res_dt["status"] == "ok", res_dt
    assert drv.double_taps and drv.double_taps[0][2] == 135
    assert isinstance(res_dt["result"], list) and res_dt["result"][0] == {"k": 1}
    assert res_dt["result"][1]["package"] == "com.demo.app"

    res_bad_swipe = rt.script_runner.run_script('swipe("up", "normal")', profile="full", sleep_fn=lambda _: None)
    assert res_bad_swipe["status"] == "runtime_error" and res_bad_swipe["reason"] == "TypeError"
    rt.close()

    # 5c. AdbDriver._adb retries transient wireless mDNS 'not found' and succeeds on attempt 3
    adb = AdbDriver(serial="adb-fake._tcp")
    adb._serial = "adb-fake._tcp"
    calls = {"n": 0}

    def _fake_run(cmd, capture_output=True, timeout=None):
        calls["n"] += 1
        if calls["n"] < 3:
            return subprocess.CompletedProcess(cmd, 1, b"", b"adb: device 'adb-fake._tcp' not found")
        return subprocess.CompletedProcess(cmd, 0, b"ok_out", b"")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(subprocess, "run", _fake_run)
        mp.setattr(time, "sleep", lambda _: None)
        assert adb._adb("shell", "echo ok") == b"ok_out"
        assert calls["n"] == 3

        # Unauthorized must NOT retry
        calls["n"] = 0
        mp.setattr(
            subprocess,
            "run",
            lambda cmd, **kw: (calls.__setitem__("n", calls["n"] + 1) or subprocess.CompletedProcess(cmd, 1, b"", b"error: device unauthorized")),
        )
        with pytest.raises(DeviceError):
            adb._adb("shell", "echo hi")
        assert calls["n"] == 1


def test_p0_6_supervision_error_streak_report_preserve_and_commander_tools(tmp_path: Path):
    sup = SubtaskSupervisor(media=MediaStore(tmp_path / "m"))
    sup.start(goal="test", checkpoint_every=20, unchanged_limit=5)
    im1 = _make_img((240, 240, 240), box=(20, 100, 120, 200))
    im2 = _make_img((220, 240, 220), box=(100, 300, 220, 420))

    # Consecutive failing scripts with 1 prefix step (reset_errors=False) still accumulate to lock at 3!
    for i in range(3):
        sup.record_step(tool="press_key", args_brief="HOME", before_img=im1, after_img=im2, reset_errors=False)
        err = sup.record_error(tool="run_script", reason=f"err_{i}")
    assert err["triggered"] is True
    assert "CONSECUTIVE_ERRORS(3" in err["packet"]["trigger"]

    # Calling report() after escalated_locked preserves the original trigger!
    pkt = sup.report(summary="done")
    assert "PRE_FINISH_REVIEW (after CONSECUTIVE_ERRORS(3" in pkt["trigger"]

    # Commander plugin frontmatter includes invoke_subagent
    cmd_md = (REPO_ROOT / ".agents/plugins/toco/agents/toco-commander.md").read_text(encoding="utf-8")
    assert "invoke_subagent" in cmd_md.splitlines()[5]


def test_p0_7_roadbook_no_false_global_hit_rerank_shortcut_and_metadata(tmp_path: Path):
    dec = _StubDecision(lambda p, _: {qid: {"noul": 0.05} for qid in p["questions"]})
    rb = RoadbookV2Manager(kb_dir=tmp_path / "kb", traces_dir=tmp_path / "traces", decision_client=dec)

    # save_app_roadbook auto-extracts # H1, accepts parent_chain, injects user_tips section, and warns on legacy syntax
    saved = rb.save_app_roadbook(
        slug="demo_clock",
        app_name="时钟",
        index_body="# 时钟导航\n\n## 页面地图\n- `alarms`",
        pages={
            "alarm_edit": "# 新建与编辑闹钟\n纯触控操作。",
            "sub_item": {
                "parent_chain": ["alarms"],
                "summary": "子页",
                "body": '旧示例 type_text("x", clear=True)',
            },
        },
    )
    assert saved["ok"] is True
    assert any("已废弃语法" in w for w in saved.get("warnings") or [])
    idx_txt = (tmp_path / "kb/apps/demo_clock/index.md").read_text(encoding="utf-8")
    assert "## 用户个人经验" in idx_txt

    # Single-app query with <= top_k pages short-circuits Decision rerank (0 Decision calls!)
    dec.calls.clear()
    q_single = rb.query_roadbook(app="时钟", goal="编辑闹钟", top_k_nodes=3)
    assert q_single["found"] is True
    assert len(dec.calls) == 0
    titles = {p["id"]: p["title"] for p in q_single["pages"]}
    assert titles["alarm_edit"] == "新建与编辑闹钟"

    # Global search for unrelated app ("日历") returns found=False, hits=[] instead of force-backfilling 时钟!
    q_global = rb.query_roadbook(goal="日历")
    assert q_global["found"] is False
    assert q_global["hits"] == []


def test_p1_and_p2_ocr_prefix_2col_longshot_low_conf_extract_edges_gray_zone_and_swipe_blink(tmp_path: Path):
    # 1. _resolve_ocr_exact Tier-2 strips icon artifact prefixes uniquely
    im = _make_img()
    rt = TocoRuntime(
        TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "d", knowledge_base_dir=tmp_path / "k"),
        driver=_ScriptDriver([im]),
        decision_client=_StubDecision(),
    )
    rt.script_runner.ocr_runner = lambda ps: (
        [
            {
                "path": ps[0],
                "width": 360,
                "height": 800,
                "blocks": [
                    {"text": "Q 搜索设置", "x0": 0.1, "y0": 0.10, "x1": 0.6, "y1": 0.14},
                    {"text": "TT 文本", "x0": 0.6, "y0": 0.70, "x1": 0.85, "y1": 0.74},
                    {"text": "山月", "x0": 0.1, "y0": 0.30, "x1": 0.3, "y1": 0.34},
                ],
            }
        ],
        1.0,
    )
    assert rt.script_runner._resolve_ocr_exact(im, "搜索设置")[0] == "unique"
    assert rt.script_runner._resolve_ocr_exact(im, "文本")[0] == "unique"
    assert rt.script_runner._resolve_ocr_exact(im, "月")[0] == "unique"
    rt.close()

    # 2. _blocks_to_paragraphs: 2-column gutter guard + tall longshot relative height + [low_conf] tag
    two_col_blocks = [
        {"text": "左卡标题A", "x0": 0.04, "y0": 0.20, "x1": 0.48, "y1": 0.22},
        {"text": "右卡标题B", "x0": 0.52, "y0": 0.20, "x1": 0.96, "y1": 0.22},
        {"text": "左价格¥39", "x0": 0.04, "y0": 0.35, "x1": 0.45, "y1": 0.37},
        {"text": "右价格¥49", "x0": 0.52, "y0": 0.35, "x1": 0.95, "y1": 0.37},
        {"text": "左卡2", "x0": 0.04, "y0": 0.55, "x1": 0.45, "y1": 0.57},
        {"text": "右卡2", "x0": 0.52, "y0": 0.55, "x1": 0.95, "y1": 0.57},
        {"text": "80x", "x0": 0.04, "y0": 0.75, "x1": 0.25, "y1": 0.80, "confidence": 0.30},
    ]
    paras = _blocks_to_paragraphs(two_col_blocks)
    assert "左卡标题A" in paras and "右卡标题B" in paras
    assert not any("左卡标题A" in p and "右卡标题B" in p for p in paras)
    assert any("80x [low_conf]" in p for p in paras)

    # Tall longshot rows separated by 0.008 (h=0.004) must NOT merge!
    tall_blocks = [
        {"text": "蛋白质含量 3.2g/100ml", "x0": 0.1, "y0": 0.200, "x1": 0.4, "y1": 0.204},
        {"text": "保质期 180天", "x0": 0.42, "y0": 0.208, "x1": 0.7, "y1": 0.212},
    ]
    assert len(_blocks_to_paragraphs(tall_blocks)) == 2

    # 3. ocr_text fuzzy cross-screen dedup
    p_dedup = ocr_text(
        [im, im],
        ocr_runner=lambda ps: (
            [
                {"path": ps[0], "width": 360, "height": 800, "blocks": [{"text": "日期新鲜，老人和孩子都爱喝，性价比很六", "x0": 0.1, "y0": 0.3, "x1": 0.8, "y1": 0.34}]},
                {"path": ps[1], "width": 360, "height": 800, "blocks": [{"text": "日期新鲜，老人和孩子都爱喝，性价比很高", "x0": 0.1, "y0": 0.3, "x1": 0.8, "y1": 0.34}]},
            ],
            1.0,
        ),
    )
    assert len(p_dedup) == 1

    # 4. extract_items vertical edge requires >= 0.65 (weak 0.56 does NOT merge stacked cards!)
    stacked = [
        {"text": "商品A 48包 ¥29.78", "x0": 0.05, "y0": 0.20, "x1": 0.45, "y1": 0.25},
        {"text": "商品B 8包 ¥8.42", "x0": 0.05, "y0": 0.45, "x1": 0.45, "y1": 0.50},
    ]
    dec_edge = _StubDecision(lambda p, _: {q: {"noul": 0.90 if q.startswith("n_") else 0.56} for q in p["questions"]})
    items, _ = extract_items(
        dec_edge,
        im,
        ocr_runner=lambda ps: ([{"path": ps[0], "width": 360, "height": 800, "blocks": stacked}], 1.0),
    )
    assert len(items) == 2

    # 5. decision_ask gray-zone auto-escalation from low -> medium
    resolutions_seen: list[str] = []

    def _gray_then_clear(payload, idx):
        for part in payload["input"]:
            if part.get("type") == "image":
                resolutions_seen.append(part.get("resolution"))
        return {"ans": {"noul": 0.42 if idx == 1 else 0.88}}

    yes, sc, meta = decision_ask(_StubDecision(_gray_then_clear), "有淡灰箭头吗？", frame=im, resolution="low")
    assert yes is True and sc == 0.88 and resolutions_seen == ["low", "medium"]
    assert meta.get("escalated_from_low") is True

    # 6. compute_swipe_change ignores small bottom-edge blinking mascot on static login wall
    a = _make_img((255, 255, 255), box=(100, 300, 260, 350))
    b = a.copy()
    ImageDraw.Draw(b).rectangle((140, 680, 220, 720), fill=(255, 190, 0))  # small footer animation only (y in 85%..90%)
    chg = compute_swipe_change(a, b)
    assert chg["changed"] is False
