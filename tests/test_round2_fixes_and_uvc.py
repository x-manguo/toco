"""Targeted regression tests for Round 2 universal root-cause fixes + UVC hybrid AdbDriver."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw
import pytest

from toco.config import TocoSettings
from toco.core.supervision import SubtaskSupervisor, detect_page_loop
from toco.core.types import DeviceIdentity
from toco.devices.adb.driver import AdbDriver
from toco.hosts.mcp_server import _build_locator, build_mcp_server
from toco.runtime.controller import TocoRuntime
from toco.storage.media import MediaStore
from toco.tools.direct_coord import locate_direct_coord
from toco.tools.extract_items import ExtractedItem, ItemDeduper, _blocks_to_paragraphs
from toco.tools.roadbook_v2 import RoadbookV2Manager
from toco.tools.script_sandbox import ScriptOrchestrator
from toco.tools.text_input import GboardChipStrategy, TextInputContext


def _screen(bg: tuple[int, int, int], box: tuple[int, int, int, int] | None = None, size=(360, 800)) -> Image.Image:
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
            "response": {"answers": ans, "usage": {"total_input_tokens": 200}},
        }

    def health_probe(self) -> dict[str, Any]:
        return {"api_ok": True}


class _SeqDriver:
    def __init__(self, frames: list[Image.Image], *, ime_visible: bool | None = True):
        self.frames = frames
        self.idx = 0
        self.ime_visible = ime_visible
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int]] = []
        self.keys: list[str] = []
        self.clipboard: list[str] = []

    def identity(self) -> DeviceIdentity:
        w, h = self.frames[0].size
        return DeviceIdentity(driver="fake", serial="f0", model="Pixel_8a", screen_width=w, screen_height=h)

    def screenshot(self) -> Image.Image:
        return self.frames[min(self.idx, len(self.frames) - 1)].copy()

    def foreground_app(self) -> dict[str, Any]:
        return {"package": "com.example.demo", "activity": ".DemoActivity", "display_id": "0"}

    def tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))
        if self.idx + 1 < len(self.frames):
            self.idx += 1

    def double_tap(self, x: int, y: int, *, interval_ms: int = 80) -> None:
        self.tap(x, y)

    def long_press(self, x: int, y: int, duration_ms: int = 800) -> None:
        self.tap(x, y)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 350) -> None:
        self.swipes.append((x1, y1, x2, y2))
        if self.idx + 1 < len(self.frames):
            self.idx += 1

    def press_key(self, key: str) -> None:
        self.keys.append(key)
        if self.idx + 1 < len(self.frames):
            self.idx += 1

    def set_clipboard(self, text: str) -> dict[str, Any]:
        self.clipboard.append(text)
        return {"ok": True}

    def paste(self) -> None:
        pass

    def select_all_and_delete(self) -> None:
        pass

    def is_ime_visible(self) -> bool | None:
        return self.ime_visible


# ---------------------------------------------------------------------------
# 1. UVC Hybrid AdbDriver Coordinate Scaling & Screenshot Routing
# ---------------------------------------------------------------------------


def test_adb_driver_uvc_hybrid_coordinate_scaling_and_screenshot(monkeypatch):
    drv = AdbDriver(serial="pixel_fake", uvc_device_index=0)
    monkeypatch.setattr("toco.devices.adb.driver.discover_adb_serial", lambda **kw: "pixel_fake")

    shell_calls: list[tuple[Any, ...]] = []

    def fake_shell(*args, **kwargs):
        shell_calls.append(args)
        if args[:2] == ("getprop", "ro.product.model"):
            return "Pixel 8a"
        if args[:2] == ("getprop", "ro.product.manufacturer"):
            return "Google"
        if args[:2] == ("getprop", "ro.build.version.release"):
            return "17"
        if args[:2] == ("dumpsys", "display"):
            return "DisplayViewport{type=INTERNAL, displayId=0, uniqueId='local:123', logicalFrame=Rect(0, 0 - 1080, 2400)}"
        return ""

    monkeypatch.setattr(drv, "_shell", fake_shell)

    class _FakeGrabber:
        def __init__(self):
            self.stopped = False

        def grab_image(self, *, crop_content=True, wait_fresh=True):
            return Image.new("RGB", (486, 1080), (120, 130, 140))

        def stop(self):
            self.stopped = True

    fake_grabber = _FakeGrabber()
    drv._uvc = fake_grabber
    monkeypatch.setattr(drv, "_ensure_uvc", lambda: fake_grabber)

    ident = drv.connect()
    # Reported screen_width/height match UVC cropped image size (486x1080)
    assert (ident.screen_width, ident.screen_height) == (486, 1080)
    im = drv.screenshot()
    assert im.size == (486, 1080)

    # Tap at exact center of 486x1080 -> must map to exact center of 1080x2400 = (540, 1200)
    drv.tap(243, 540)
    tap_cmd = [c for c in shell_calls if len(c) >= 6 and c[3] == "tap"][-1]
    assert tap_cmd[4] == 540 and tap_cmd[5] == 1200

    # Long press at (486, 1080) clamps cleanly inside [0..1079, 0..2399]
    drv.long_press(486, 1080, duration_ms=600)
    lp_cmd = [c for c in shell_calls if len(c) >= 8 and c[3] == "swipe"][-1]
    assert lp_cmd[4] == 1079 and lp_cmd[5] == 2399

    drv.close()
    assert fake_grabber.stopped is True


# ---------------------------------------------------------------------------
# 2. Block 1 & 4: Supervision Decision-2 Confirm, since_step, Consecutive Errors, L2 Hook
# ---------------------------------------------------------------------------


def test_supervision_decision2_confirm_clears_false_unchanged_and_page_loop(tmp_path: Path):
    media = MediaStore(tmp_path / "media")
    same_im = _screen((245, 245, 245))
    mid1 = media.save_image(same_im, tag="a")[0]
    mid2 = media.save_image(same_im, tag="b")[0]

    # Case A: Decision-2 says the two screens are DIFFERENT (score=0.10) -> clears false unchanged!
    d2_diff = _StubDecision(lambda p, _: {"same_state": {"noul": 0.10, "confidence": 0.95}})
    sup = SubtaskSupervisor(media=media, store=None, decision_client=d2_diff)
    sup.start(goal="test", checkpoint_every=10, unchanged_limit=2)
    r1 = sup.record_step(tool="tap", args_brief="x", before_img=same_im, after_img=same_im, before_media_id=mid1, after_media_id=mid2)
    r2 = sup.record_step(tool="tap", args_brief="x", before_img=same_im, after_img=same_im, before_media_id=mid1, after_media_id=mid2)
    assert r1["screen_changed"] is True
    assert r2["triggered"] is False
    assert len(d2_diff.calls) == 2

    # Case B: Decision-2 confirms they ARE the same (score=0.95) -> triggers UNCHANGED_STREAK(2)
    d2_same = _StubDecision(lambda p, _: {"same_state": {"noul": 0.95, "confidence": 0.99}})
    sup2 = SubtaskSupervisor(media=media, store=None, decision_client=d2_same)
    sup2.start(goal="test", checkpoint_every=10, unchanged_limit=2)
    sup2.record_step(tool="tap", args_brief="x", before_img=same_im, after_img=same_im, before_media_id=mid1, after_media_id=mid2)
    r_hit = sup2.record_step(tool="tap", args_brief="x", before_img=same_im, after_img=same_im, before_media_id=mid1, after_media_id=mid2)
    assert r_hit["triggered"] is True
    assert "UNCHANGED_STREAK" in r_hit["packet"]["trigger"]

    # Case C: Consecutive error breaker locks at 3 consecutive errors
    sup3 = SubtaskSupervisor(media=media, store=None)
    sup3.start(goal="err test", checkpoint_every=10)
    assert sup3.record_error(tool="tap", reason="not_found")["triggered"] is False
    assert sup3.record_error(tool="tap", reason="not_found")["triggered"] is False
    e3 = sup3.record_error(tool="tap", reason="not_found")
    assert e3["triggered"] is True and "CONSECUTIVE_ERRORS(3" in e3["packet"]["trigger"]


def test_detect_page_loop_respects_since_step_after_resume(tmp_path: Path):
    media = MediaStore(tmp_path / "media")
    img_a = _screen((245, 245, 245), box=(20, 120, 180, 260))
    img_b = _screen((30, 40, 50), box=(160, 400, 320, 620))
    sup = SubtaskSupervisor(media=media, store=None)
    sup.start(goal="loop", checkpoint_every=20, unchanged_limit=5, loop_repeat=3)
    # Build A -> B -> A -> B -> A triggers PAGE_OSCILLATION/PAGE_LOOP
    seq = [img_a, img_b, img_a, img_b]
    for i in range(3):
        sup.record_step(tool="tap", args_brief=f"s{i}", before_img=seq[i], after_img=seq[i + 1])
    # Resume advances last_reviewed_step = 3
    sup.resume(handover_note="go on")
    # 1 more step after resume must NOT re-trigger from pre-resume records!
    r_after = sup.record_step(tool="tap", args_brief="post_resume", before_img=img_b, after_img=img_a)
    assert r_after["triggered"] is False
    assert detect_page_loop(sup.load_state().records, since_step=3) is None


def test_mcp_l2_run_script_hook_passes_before_img_and_halts_on_unchanged(tmp_path: Path):
    static_im = _screen((240, 240, 240), box=(50, 200, 280, 360))
    drv = _SeqDriver([static_im, static_im, static_im, static_im])
    dec = _StubDecision(lambda p, _: {"same_state": {"noul": 0.96}, "target_exist": {"noul": 0.95}, "target_x": {"choice": "25", "probabilities": {"25": 0.95}}, "target_y": {"choice": "25", "probabilities": {"25": 0.95}}, "popup_present": {"noul": 0.01}, "popup_kind": {"choice": "none"}})
    rt = TocoRuntime(TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "data", knowledge_base_dir=tmp_path / "kb"), driver=drv, decision_client=dec)
    server = build_mcp_server(rt)
    tools = {t.name: t.fn for t in server._tool_manager.list_tools()}

    st = json.loads(tools["subtask_control"](action="start", goal="L2 script test", checkpoint_every=10, unchanged_limit=2)[0].text)
    tok = st["data"]["supervisor_token"]

    # L2 run_script runs 3 taps on static screen -> _l2_hook passes before_img cleanly (no TypeError!) and halts at step 2!
    out = tools["run_script"](
        code='tap(intent="点保存", wait="instant")\ntap(intent="再点保存", wait="instant")\ntap(intent="第三次", wait="instant")',
        summary="L2连点测试",
        profile="operator",
    )
    pkt = json.loads(out[0].text)
    assert pkt["status"] == "escalate"
    assert "UNCHANGED_STREAK" in pkt["data"]["reason"]
    assert pkt["data"]["supervision"]["packet"]["collage_media_id"] is not None
    assert pkt["data"]["actions_done"] == 2
    tools["subtask_control"](action="finish", supervisor_token=tok)


# ---------------------------------------------------------------------------
# 3. Block 2, 3, 4, 5: Standard getattr/hasattr, Strict Frame, FLAG_SECURE, Full-Screen Risk,
#    Locator Auto-Coord, Gboard Fast-Fail, RunRecorder Span & inspect_run("latest"), include_screenshot
# ---------------------------------------------------------------------------


def test_sandbox_getattr_strict_frame_aliases_flag_secure_and_stale_xy(tmp_path: Path):
    im1 = _screen((245, 245, 245), box=(40, 200, 300, 340))
    im2 = _screen((220, 235, 250), box=(100, 420, 320, 620))
    black = Image.new("RGB", (360, 800), (0, 0, 0))

    def fake_ocr(paths):
        return (
            [{"path": p, "width": 360, "height": 800, "blocks": [{"text": "纯牛奶16盒", "x0": 0.1, "y0": 0.3, "x1": 0.5, "y1": 0.38}]} for p in paths],
            2.0,
        )

    def dec_fn(payload, _):
        ans = {}
        for qid in payload["questions"]:
            if qid.startswith(("n_", "e_", "f_")):
                ans[qid] = {"noul": 0.95}
            elif qid == "ans":
                ans[qid] = {"noul": 0.10}  # condition=False to test non-shortcircuiting!
        return ans

    # 3a. Standard getattr/hasattr works & blocks dunder; strict frame check rejects raw string
    drv = _SeqDriver([im1, im2, im2])
    rt = TocoRuntime(TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "data", knowledge_base_dir=tmp_path / "kb"), driver=drv, decision_client=_StubDecision(dec_fn))
    rt.script_runner.ocr_runner = fake_ocr

    code_ok = """
f0 = snapshot("p0")
items = extract_items(f0)
assert hasattr(items[0], "text") and not hasattr(items[0], "__class__")
t = getattr(items[0], "text")
dunder_blocked = False
try:
    getattr(items[0], "_secret")
except AttributeError:
    dunder_blocked = True

# Invalid string passed to ocr_text raises catchable ActionError (never FileNotFoundError!)
bad_ocr = False
try:
    ocr_text("时钟")
except ActionError:
    bad_ocr = True

# see() with unrelated exact_text + condition MUST NOT short-circuit past condition!
cond_val = see("键盘是否已收起", exact_text="纯牛奶16盒")

# Swipe to new page, then clicking stale items[0].xy MUST raise stale_item_xy ActionError!
swipe("up", wait="instant")
stale_caught = False
try:
    tap(xy=items[0].xy, wait="instant")
except ActionError as e:
    stale_caught = "过期" in str(e) or "stale" in str(e).lower()

# tap supports multi-tap count=N, and pure-touch type_text rejects removed keyboard flags
tap(xy=[500, 500], count=3, interval_ms=5, wait="instant")
legacy_tt_rejected = False
try:
    type_text("hello", clear_first=True, press_enter=True, wait="instant")
except TypeError:
    legacy_tt_rejected = True

result = {
    "t": t,
    "dunder_blocked": dunder_blocked,
    "bad_ocr": bad_ocr,
    "cond_val": cond_val,
    "stale_caught": stale_caught,
    "legacy_tt_rejected": legacy_tt_rejected,
}
"""
    res = rt.script_runner.run_script(code_ok, profile="full", sleep_fn=lambda _: None)
    assert res["status"] == "ok", res
    assert res["result"] == {
        "t": "纯牛奶16盒",
        "dunder_blocked": True,
        "bad_ocr": True,
        "cond_val": False,
        "stale_caught": True,
        "legacy_tt_rejected": True,
    }
    assert len(drv.taps) == 3

    # Verify RunRecorder span wrote status & summary, and inspect_run("latest") resolves to this session's root_run_id
    insp = rt.readonly.inspect_run("latest", mode="children")
    assert insp.ok is True
    assert insp.run_id == rt.root_run_id
    rs_children = [c for c in insp.data["children"] if c["name"] == "run_script"]
    assert len(rs_children) == 1 and rs_children[0]["status"] == "ok"

    # 3b. FLAG_SECURE pure-black screen halts wait_until immediately instead of waiting 8s
    drv_blk = _SeqDriver([black, black])
    rt_blk = TocoRuntime(TocoSettings(repo_root=tmp_path / "b", data_dir=tmp_path / "b/data", knowledge_base_dir=tmp_path / "b/kb"), driver=drv_blk, decision_client=_StubDecision(dec_fn))
    res_blk = rt_blk.script_runner.run_script('wait_until("页面加载完成", timeout=5.0)', profile="full", sleep_fn=lambda _: None)
    assert res_blk["status"] == "escalated" and res_blk["reason"] == "flag_secure_screen"

    # 3c. Full-screen payment page triggers POPUP_RISK in locate_direct_coord
    dec_pay = _StubDecision(lambda p, _: {
        "target_exist": {"noul": 0.92},
        "target_x": {"choice": "25", "probabilities": {"25": 0.9}},
        "target_y": {"choice": "45", "probabilities": {"45": 0.9}},
        "popup_present": {"noul": 0.91},
        "popup_kind": {"choice": "auth_or_risk", "confidence": 0.96},
    })
    loc_pay = locate_direct_coord(dec_pay, im1, "立即支付")
    assert loc_pay["route"] == "POPUP_RISK"


def test_locator_auto_coord_gboard_fast_fail_and_run_script_screenshot(tmp_path: Path):
    # Locator with x, y + visual_appearance auto-routes to coord instead of failing vision
    loc = _build_locator(x=250.0, y=500.0, visual_appearance="顶部按钮")
    assert loc.kind == "coord"

    # Gboard fast-fail when ime_visible is False (0 locate calls, 0 clipboard writes)
    drv_no_ime = _SeqDriver([_screen((255, 255, 255))], ime_visible=False)
    strat = GboardChipStrategy(refresh_wait_s=0.0)
    out = strat.input_text(TextInputContext(driver=drv_no_ime, locators=None), "测试")  # type: ignore[arg-type]
    assert out.ok is False and out.error_code == "ime_not_visible"
    assert drv_no_ime.clipboard == []

    # run_script(profile="full", include_screenshot=True) ACTUALLY attaches image & syncs last_snapshot
    im = _screen((245, 245, 245), box=(20, 20, 100, 100))
    rt = TocoRuntime(TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "data", knowledge_base_dir=tmp_path / "kb"), driver=_SeqDriver([im, im]), decision_client=_StubDecision())
    server = build_mcp_server(rt)
    fn_rs = server._tool_manager._tools["run_script"].fn
    mcp_res = fn_rs(code='f = snapshot("check")\nresult = f.media_id', summary="看图", profile="full", include_screenshot=True)
    assert len(mcp_res) == 2  # TextContent + ImageContent!
    payload = json.loads(mcp_res[0].text)
    assert payload["data"]["latest_screenshot_path"]
    assert payload["data"]["foreground_package"] == "com.example.demo"
    assert rt._get_last_snapshot() is not None and rt._get_last_snapshot().media_id == payload["data"]["latest_media_id"]


# ---------------------------------------------------------------------------
# 4. Block 6: 2-Col Paragraph Split, UVC Height-Scaled Deduper, Roadbook Merge
# ---------------------------------------------------------------------------


def test_block6_paragraph_2col_split_uvc_deduper_and_roadbook_merge(tmp_path: Path):
    # Two-column prices on same Y with horizontal gap > 0.08 MUST NOT merge into one line
    blocks = [
        {"text": "¥29.9", "x0": 0.05, "y0": 0.40, "x1": 0.18, "y1": 0.43},
        {"text": "¥59.9", "x0": 0.55, "y0": 0.40, "x1": 0.68, "y1": 0.43},
        {"text": "包邮", "x0": 0.20, "y0": 0.40, "x1": 0.28, "y1": 0.43},
    ]
    paras = _blocks_to_paragraphs(blocks)
    assert paras == ["¥29.9 包邮", "¥59.9"]

    # ItemDeduper at 486x1080 UVC height upgrades a clipped short entry to fuller entry
    im_uvc = _screen((250, 250, 250), size=(486, 1080))
    dedup = ItemDeduper(y_tol_px=135.0)
    it_short = ExtractedItem(id=1, text="伊利纯牛奶", bbox=[50, 500, 450, 560], xy=[250, 530], n_blocks=1)
    it_full = ExtractedItem(id=1, text="伊利纯牛奶 250ml*24盒 整箱装 ¥45.9", bbox=[50, 500, 450, 620], xy=[250, 540], n_blocks=3)
    first, _ = dedup.filter_new(im_uvc, [it_short])
    assert len(first) == 1
    second, _ = dedup.filter_new(im_uvc, [it_full])
    assert len(second) == 1 and "24盒" in second[0].text

    # save_app_roadbook preserves existing frontmatter and maps `breadcrumb` -> `path`
    mgr = RoadbookV2Manager(kb_dir=tmp_path / "kb", traces_dir=tmp_path / "traces")
    mgr.save_app_roadbook(
        slug="demo",
        app_name="演示",
        pages={"sub": {"title": "子页", "parent": "home", "breadcrumb": "首页 > 子页", "aliases": ["别名1"], "body": "初始正文"}},
    )
    # Incremental update without parent/aliases must preserve existing frontmatter!
    mgr.save_app_roadbook(
        slug="demo",
        pages={"sub": {"body": "更新后正文"}},
    )
    pfile = tmp_path / "kb" / "apps" / "demo" / "pages" / "sub.md"
    txt = pfile.read_text(encoding="utf-8")
    assert "parent: home" in txt
    assert "首页 > 子页" in txt
    assert "别名1" in txt
    assert "更新后正文" in txt
