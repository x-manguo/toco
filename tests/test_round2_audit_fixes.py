"""Regression tests for the 10 verified Round 2 deep-audit fixes."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw
import pytest

from toco.config import TocoSettings
from toco.core.supervision import StepRecord, SubtaskSupervisor, compute_masked_dhash
from toco.core.types import DeviceError
from toco.devices.adb.driver import AdbDriver
from toco.devices.base import DeviceGate
from toco.hosts.mcp_server import build_mcp_server
from toco.runtime.controller import TocoRuntime
from toco.storage.db import RunStore
from toco.storage.media import MediaStore
from toco.tools.extract_items import (
    ExtractedItem,
    ItemDeduper,
    _pack_collages,
    decision_filter,
    decision_pick_images,
)
from toco.tools.recorder import RunRecorder
from toco.tools.roadbook_v2 import RoadbookV2Manager
from toco.tools.script_sandbox import ScriptOrchestrator
from toco.tools.wait_settle import compute_masked_change


def _pattern_img(seed: int, size: tuple[int, int] = (240, 480)) -> Image.Image:
    im = Image.new("RGB", size, (240, 240, 240))
    d = ImageDraw.Draw(im)
    if seed % 2 == 0:
        d.rectangle([10, 60, 120, 420], fill=(20, 80, 220))
        d.rectangle([130, 100, 230, 260], fill=(230, 180, 40))
    else:
        d.rectangle([10, 60, 230, 160], fill=(200, 30, 50))
        d.rectangle([10, 200, 230, 320], fill=(30, 160, 80))
        d.rectangle([10, 350, 110, 440], fill=(40, 40, 40))
    return im


class _MockDecisionClient:
    def __init__(self, handler):
        self.handler = handler
        self.payloads: list[dict[str, Any]] = []

    def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.payloads.append(payload)
        ans = self.handler(payload, len(self.payloads))
        return {
            "api_ok": True,
            "latency_ms": 12.0,
            "http_status": 200,
            "response": {"answers": ans, "usage": {"total_input_tokens": 120}},
        }


class _StubDriver:
    def __init__(self, frames: list[Image.Image] | None = None):
        self.frames = list(frames or [_pattern_img(0)])
        self.idx = 0
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int]] = []
        self.keys: list[str] = []

    def screenshot(self) -> Image.Image:
        im = self.frames[min(self.idx, len(self.frames) - 1)]
        if self.idx < len(self.frames) - 1:
            self.idx += 1
        return im.copy()

    def tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))

    def double_tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))

    def long_press(self, x: int, y: int, duration_ms: int = 800) -> None:
        self.taps.append((x, y))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 380) -> None:
        self.swipes.append((x1, y1, x2, y2))

    def press_key(self, key: str) -> None:
        self.keys.append(key)

    def foreground_app(self) -> dict[str, Any]:
        return {"package": "com.demo.app", "activity": ".MainActivity", "display_id": "0"}

    def check_health(self) -> dict[str, Any]:
        return {"ok": True, "adb_ok": True}

    def close(self) -> None:
        return None


# 1. Supervision loop reference same-phase fix + RunRecorder billing
def test_supervision_loop_reference_same_phase_and_billing(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "toco.db")
    media = MediaStore(tmp_path / "media")
    sid, root_id = store.create_session(title="sup_phase_test")
    recorder = RunRecorder(store, sid, root_id)

    img_a = _pattern_img(0)  # Page A (blue/yellow)
    img_b = _pattern_img(1)  # Page B (red/green)
    mid_a, _, _ = media.save_image(img_a, tag="page_a")
    mid_b, _, _ = media.save_image(img_b, tag="page_b")
    dh_a = compute_masked_dhash(img_a)
    dh_b = compute_masked_dhash(img_b)

    records = [
        StepRecord(step=1, actor="L2", tool="tap", args_brief="a1", dhash=dh_a, after_media_id=mid_a),
        StepRecord(step=2, actor="L2", tool="tap", args_brief="b1", dhash=dh_b, after_media_id=mid_b),
        StepRecord(step=3, actor="L2", tool="tap", args_brief="a2", dhash=dh_a, after_media_id=mid_a),
        StepRecord(step=4, actor="L2", tool="tap", args_brief="b2", dhash=dh_b, after_media_id=mid_b),
    ]

    dc = _MockDecisionClient(lambda _p, _n: {"same_state": {"noul": 0.95}})
    sup = SubtaskSupervisor(media=media, store=store, decision_client=dc, recorder=recorder)

    # For PAGE_OSCILLATION(S1->S2->S3->S4), S4 (Page B) MUST compare against same-phase S2 (Page B), NOT opposite-phase S3 (Page A)!
    ref_img = sup._find_loop_reference_image(records, "PAGE_OSCILLATION(S1->S2->S3->S4)")
    assert ref_img is not None
    assert compute_masked_dhash(ref_img) == dh_b

    # Confirm same_state records usage into SQLite model_calls via RunRecorder
    assert sup._confirm_same_state(ref_img, img_b, reason="page_loop") is True
    totals = store.get_session_totals(sid)
    assert totals["model_calls"] == 1
    assert totals["input_tokens"] == 120


# 2. Dark-mode isoluminant highlight detection in wait_settle.py
def test_wait_settle_detects_dark_mode_isoluminant_highlight() -> None:
    im1 = Image.new("RGB", (486, 1080), (24, 24, 26))
    im2 = Image.new("RGB", (486, 1080), (24, 24, 26))
    d1, d2 = ImageDraw.Draw(im1), ImageDraw.Draw(im2)
    # Gray chip (#262626) -> Dark-red selected chip (#461d21), nearly identical grayscale luminance!
    d1.rectangle([40, 360, 220, 440], fill=(38, 38, 38))
    d2.rectangle([40, 360, 220, 440], fill=(70, 29, 33))
    chg = compute_masked_change(im1, im2)
    assert chg["changed"] is True
    assert chg["max_tile_changed_ratio"] > 0.10


# 3. OCR bottom tab band [0.045..0.955], FLAG_SECURE on tap/snapshot, see() auth_or_risk hitchhike, run_script snapshots/run_id
def test_sandbox_ocr_bottom_tab_flag_secure_see_redline_and_snapshots(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "toco.db")
    media = MediaStore(tmp_path / "media")
    sid, root_id = store.create_session(title="sb_test")
    recorder = RunRecorder(store, sid, root_id)

    def ocr_bottom_tab(paths: list[str]):
        return (
            [
                {
                    "path": p,
                    "width": 486,
                    "height": 1080,
                    "blocks": [
                        {"text": "12:00", "x0": 0.05, "y0": 0.01, "x1": 0.15, "y1": 0.03, "conf": 1.0},
                        {"text": "世界时钟", "x0": 0.20, "y0": 0.922, "x1": 0.35, "y1": 0.946, "conf": 1.0},
                        {"text": "系统导航", "x0": 0.45, "y0": 0.965, "x1": 0.55, "y1": 0.990, "conf": 1.0},
                    ],
                }
                for p in paths
            ],
            2.0,
        )

    drv = _StubDriver([_pattern_img(0), _pattern_img(1)])
    dc = _MockDecisionClient(lambda _p, _n: {"ans": {"noul": 0.9}})
    orch = ScriptOrchestrator(
        driver=drv,
        gate=DeviceGate(tmp_path / "dev.lock"),
        decision_client=dc,
        media=media,
        recorder=recorder,
        ocr_runner=ocr_bottom_tab,
    )

    # Bottom tab at cy=0.934 succeeds, while status bar (0.02) and sys nav (0.977) remain filtered
    st_tab, pt = orch._resolve_ocr_exact(_pattern_img(0), "世界时钟")
    assert st_tab == "unique" and pt is not None
    assert orch._resolve_ocr_exact(_pattern_img(0), "12:00")[0] == "not_found"
    assert orch._resolve_ocr_exact(_pattern_img(0), "系统导航")[0] == "not_found"

    # run_script returns real span run_id (not root_id), duration_ms > 0, and snapshots map
    res = orch.run_script('snapshot("my_snap")\ntap(exact_text="世界时钟", wait="instant")', sleep_fn=lambda _: None)
    assert res["status"] == "ok", res
    assert res["run_id"] != root_id
    assert res["duration_ms"] >= 0.0
    assert "my_snap" in res["snapshots"]
    assert Path(res["snapshots"]["my_snap"]["path"]).is_file()

    # FLAG_SECURE pure-black frame after tap immediately escalates (0-Token)
    black = Image.new("RGB", (486, 1080), (0, 0, 0))
    drv_sec = _StubDriver([_pattern_img(0), black, black])
    orch_sec = ScriptOrchestrator(
        driver=drv_sec,
        gate=DeviceGate(tmp_path / "dev2.lock"),
        decision_client=dc,
        media=media,
        recorder=recorder,
    )
    res_sec = orch_sec.run_script('tap(xy=[500, 500], wait="instant")', sleep_fn=lambda _: None)
    assert res_sec["status"] == "escalated"
    assert res_sec["reason"] == "flag_secure_screen"

    # see() hitchhikes auth_or_risk popup redline and halts immediately
    dc_risk = _MockDecisionClient(
        lambda _p, _n: {
            "ans": {"noul": 0.1},
            "popup_present": {"noul": 0.95},
            "popup_kind": {"choice": "auth_or_risk", "confidence": 0.96},
        }
    )
    orch_risk = ScriptOrchestrator(
        driver=_StubDriver([_pattern_img(0)]),
        gate=DeviceGate(tmp_path / "dev3.lock"),
        decision_client=dc_risk,
        media=media,
        recorder=recorder,
    )
    res_risk = orch_risk.run_script('see("是否到达首页")', sleep_fn=lambda _: None)
    assert res_risk["status"] == "escalated"
    assert res_risk["reason"] == "guard_safety_popup"


# 4. MCP supervision lock bypass fix, red-dot point_norm passthrough, status(include_image=True), inspect_run limit
def test_mcp_supervision_no_bypass_markers_status_image_and_inspect_limit(tmp_path: Path) -> None:
    settings = TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "data")
    drv = _StubDriver([_pattern_img(0), _pattern_img(1), _pattern_img(0), _pattern_img(1)])
    dc = _MockDecisionClient(
        lambda _p, _n: {
            "same_state": {"noul": 0.1},
            "target_exist": {"noul": 0.96},
            "target_x": {"choice": "12", "confidence": 0.95, "probabilities": {"12": 0.95}},
            "target_y": {"choice": "20", "confidence": 0.95, "probabilities": {"20": 0.95}},
            "popup_present": {"noul": 0.01},
            "popup_kind": {"choice": "none", "confidence": 0.99},
        }
    )
    rt = TocoRuntime(settings=settings, driver=drv, decision_client=dc)
    server = build_mcp_server(rt)

    async def _run():
        # Start supervision with checkpoint_every=2
        await server.call_tool("subtask_control", {"action": "start", "goal": "test", "checkpoint_every": 2})
        # Observe once so initial_snapshot exists for first run_script step
        await server.call_tool("observe", {"include_screenshot": False})

        # Even if L2 calls run_script with profile="full", backend forces operator -> PIL/numpy still rejected!
        r_blocked_pil = await server.call_tool(
            "run_script",
            {
                "code": 'import numpy as np\ntap(xy=[250, 400], wait="instant")',
                "profile": "full",
                "summary": "test_l2_pil_blocked",
                "include_screenshot": False,
            },
        )
        c_b = r_blocked_pil.content if hasattr(r_blocked_pil, "content") else r_blocked_pil
        env_b = json.loads(c_b[0].text)
        assert env_b["ok"] is False

        # Valid script (including direct 0..1000 xy) under forced operator profile triggers checkpoint_every=2 hook & lock!
        r1 = await server.call_tool(
            "run_script",
            {
                "code": 'tap(intent="页面确认按钮", wait="instant")\nswipe("up", wait="instant")',
                "profile": "full",
                "summary": "test_hook",
                "include_screenshot": False,
            },
        )
        c1 = r1.content if hasattr(r1, "content") else r1
        env1 = json.loads(c1[0].text)
        assert env1["run_id"] != rt.root_run_id

        # Step records must have real point_norm/start_norm AND marked_media_id!
        st = rt.supervisor.load_state()
        assert len(st.records) == 2
        assert st.records[0].point_norm is not None
        assert st.records[0].marked_media_id is not None
        assert st.records[1].start_norm is not None and st.records[1].end_norm is not None
        assert st.status == "checkpoint_locked"

        # Soft lock MUST block subsequent run_script(profile="full") too!
        r2 = await server.call_tool(
            "run_script",
            {"code": 'tap(intent="确认按钮", wait="instant")', "profile": "full", "include_screenshot": False},
        )
        c2 = r2.content if hasattr(r2, "content") else r2
        env2 = json.loads(c2[0].text)
        assert env2["error_code"] == "SUBTASK_LOCKED"

        # status(include_image=True) MUST include collage image content!
        r_st = await server.call_tool("subtask_control", {"action": "status", "include_image": True})
        c_st = r_st.content if hasattr(r_st, "content") else r_st
        assert len(c_st) >= 2  # TextContent + ImageContent (or file ref)
        st_env = json.loads(c_st[0].text)
        assert st_env["screenshot_id"] is not None

    asyncio.run(_run())

    # Verify inspect_run("latest", limit=2) truncates earlier children cleanly
    for i in range(5):
        with rt.recorder.span(kind="tool", name=f"dummy_{i}") as sp:
            sp.status = "ok"
    insp = rt.readonly.inspect_run("latest", mode="children", limit=2)
    assert insp.ok is True
    assert len(insp.data["children"]) == 2
    assert insp.data["total_children"] >= 5
    assert insp.data["truncated_earlier"] == insp.data["total_children"] - 2


# 5. Decision-2 filter dedup, 1080p collage, single-frame pick 0-API, ItemDeduper interval overlap
def test_extract_items_filter_collage_pick_and_interval_dedup() -> None:
    # decision_filter must NOT repeat criteria inside each f_i question
    long_crit = "保留常规纯牛奶整箱装且单盒低于3元，排除酸奶乳饮料与临期"
    dc = _MockDecisionClient(lambda p, _n: {k: {"noul": 0.9} for k in p["questions"]})
    kept, _ = decision_filter(dc, ["特仑苏纯牛奶16盒 ¥42", "蒙牛纯牛奶24盒 ¥48"], long_crit)
    assert len(kept) == 2
    sent_qs = dc.payloads[0]["questions"]
    for q in sent_qs.values():
        assert long_crit not in q["instructions"]

    # _pack_collages preserves 486x1080 UVC frames at 1:1 (default cell_max_h=1080)
    uvc1 = Image.new("RGB", (486, 1080), (100, 100, 100))
    uvc2 = Image.new("RGB", (486, 1080), (120, 120, 120))
    cols = _pack_collages([uvc1, uvc2])
    assert len(cols) == 1
    assert cols[0].size[1] == 1080
    assert cols[0].size[0] == 486 * 2 + 6

    # decision_pick_images on 1 frame makes 0 Decision-2 API calls
    dc_zero = _MockDecisionClient(lambda _p, _n: {})
    p1 = decision_pick_images(dc_zero, [uvc1], criteria="价格")
    assert p1["picked_indices"] == [0]
    assert len(dc_zero.payloads) == 0

    # ItemDeduper catches half-clipped card whose center drifted > eff_y_tol using [gy0, gy1] overlap
    # Create a non-periodic 486x1600 textured feed so 8-band scroll delta recovers exact dy=450px
    import numpy as np

    rng = np.random.default_rng(42)
    arr = rng.integers(40, 230, size=(1600, 486, 3), dtype=np.uint8)
    tall = Image.fromarray(arr, mode="RGB")
    pg0 = tall.crop((0, 0, 486, 1080))
    pg1 = tall.crop((0, 450, 486, 1530))

    dedup = ItemDeduper(y_tol_px=135.0)  # eff_y_tol at h=1080 is ~60.75px
    # Card occupies y=[500..900] px on pg0 -> norm [463..833], center cy=648 (700px)
    it0 = ExtractedItem(id=1, text="君乐宝悦鲜活鲜牛奶950ml整箱装特惠", bbox=[20, 463, 480, 833], xy=[250, 648])
    out0, _ = dedup.filter_new(pg0, [it0])
    assert len(out0) == 1

    # On pg1 (shifted +450px), same card's top half is clipped off, remaining visible y=[250..450] (global [700..900]),
    # so center cy drifts by +100px (>60.75px!) AND text differs enough that SequenceMatcher < 0.78!
    it1_clipped = ExtractedItem(id=2, text="鲜牛奶950ml整箱 ¥39.9 已拼10万+", bbox=[20, 231, 480, 417], xy=[250, 324])
    out1, meta1 = dedup.filter_new(pg1, [it1_clipped])
    assert meta1["dy_px"] == pytest.approx(450.0, abs=15.0)
    assert meta1["dedup_skipped"] == 1
    assert out1 == []


# 6. Clipboard auto-heal, roadbook_v2 fixes, and back_until(on_miss="return_false")
def test_clipboard_auto_heal_roadbook_fixes_and_back_until(tmp_path: Path) -> None:
    # Clipboard auto-heal
    class _FlakyBridge:
        def __init__(self):
            self.calls = 0

        def set_clipboard(self, text: str) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                raise DeviceError("connection refused")
            return {"ok": True, "text": text}

    drv = AdbDriver(serial="fake", bridge=_FlakyBridge())
    started_called = {"n": 0}
    drv.start_bridge = lambda **_kw: (started_called.__setitem__("n", started_called["n"] + 1) or {"started": True})  # type: ignore[method-assign]
    resp = drv.set_clipboard("牛奶")
    assert resp["ok"] is True
    assert started_called["n"] == 1

    # roadbook_v2: spaced first alias never produces macros.None, query returns dir, empty parent normalized
    kb_dir = tmp_path / "kb"
    app_dir = kb_dir / "apps" / "google_maps"
    (app_dir / "pages").mkdir(parents=True)
    (app_dir / "index.md").write_text(
        "---\napp_name: Google Maps\naliases: [Google Maps, gmaps]\n---\n# Google Maps\n",
        encoding="utf-8",
    )
    (app_dir / "pages" / "home.md").write_text(
        "---\nid: home\ntitle: 首页\nparent:\nsummary: 地图首页\n---\n# 首页\n",
        encoding="utf-8",
    )
    mgr = RoadbookV2Manager(kb_dir=kb_dir, traces_dir=tmp_path / "traces")
    q = mgr.query_roadbook("Google Maps", use_decision_rerank=False)
    assert q["found"] is True
    assert q["macro_namespace"] == "macros.gmaps"
    assert q["dir"] == str(app_dir)

    # back_until(on_miss="return_false") stops early on launcher and returns False without escalating
    store = RunStore(tmp_path / "toco_bu.db")
    media = MediaStore(tmp_path / "media_bu")
    sid, root_id = store.create_session(title="bu_test")
    recorder = RunRecorder(store, sid, root_id)
    bu_drv = _StubDriver([_pattern_img(0), _pattern_img(1)])
    # Simulate exiting back to system launcher after 1 BACK key press (0ms foreground_app launcher guard!)
    bu_drv.foreground_app = lambda: (  # type: ignore[method-assign]
        {"package": "com.google.android.apps.nexuslauncher", "activity": ".NexusLauncherActivity"}
        if len(bu_drv.keys) >= 1
        else {"package": "com.example.shop", "activity": ".DetailActivity"}
    )

    def bu_handler(payload, _n):
        q_txt = payload["questions"]["ans"]["instructions"]
        if "桌面主页" in q_txt:
            return {"ans": {"noul": 0.95}}  # detected launcher -> must break immediately!
        return {"ans": {"noul": 0.05}}  # not target page

    orch = ScriptOrchestrator(
        driver=bu_drv,
        gate=DeviceGate(tmp_path / "dev_bu.lock"),
        decision_client=_MockDecisionClient(bu_handler),
        media=media,
        recorder=recorder,
    )
    res = orch.run_script(
        'ok = macros.back_until("列表页", max_backs=4, on_miss="return_false")\nresult = ok',
        sleep_fn=lambda _: None,
    )
    assert res["status"] == "ok", res
    assert res["result"] is False
    # Pressed BACK only once before launcher guard stopped it (not 4 times!)
    assert len(bu_drv.keys) == 1
