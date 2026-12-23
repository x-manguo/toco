"""Regression tests covering Official 10-Demo Deep Audit fixes (P0 + P1 + Pre-Tap ROI Guard)."""
from __future__ import annotations

import asyncio
import http.client
import json
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from tests.test_tools_e2e import AlwaysCenterDecisionClient, FakeDeviceDriver
from toco.config import TocoSettings
from toco.hosts.mcp_server import build_mcp_server
from toco.models.gateway import GeminiDecisionsGateway
from toco.runtime.controller import TocoRuntime
from toco.tools._rapidocr_worker import _merge_tiled_blocks
from toco.tools.extract_items import ocr_text
from toco.tools.locate import Locator, OcrLocatorBackend
from toco.tools.ocr_engine import match_ocr_exact_blocks
from toco.tools.roadbook_v2 import RoadbookV2Manager
from toco.tools.script_sandbox import DEFAULT_BUILTIN_MACROS
from toco.tools.stitch import stitch_screenshots
from toco.tools.wait_settle import compute_local_roi_drift

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_p0_1_gateway_zero_ms_reconnect_on_remote_disconnected(monkeypatch):
    gw = GeminiDecisionsGateway(api_key="dummy-key", idle_reset_s=10.0)
    sleeps: list[float] = []
    monkeypatch.setattr("toco.models.gateway.time.sleep", lambda s: sleeps.append(float(s)))

    attempts = {"n": 0}

    class _FakeResp:
        status = 200

        def read(self) -> bytes:
            return b'{"answers":{"ok":{"noul":0.95}}}'

    class _FakeConn:
        def request(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None) -> None:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise http.client.RemoteDisconnected("Remote end closed connection without response")

        def getresponse(self) -> _FakeResp:
            return _FakeResp()

        def close(self) -> None:
            pass

    monkeypatch.setattr("toco.models.gateway.http.client.HTTPSConnection", lambda host, timeout=25.0: _FakeConn())

    out = gw.create_decision({"model": "gemini-decision-2", "input": [], "questions": {}})
    assert out["api_ok"] is True
    assert attempts["n"] == 2
    assert sleeps == [], f"Expected 0ms silent reconnect without sleep, got sleeps={sleeps}"


def test_p0_2_local_roi_drift_and_pre_tap_guard_relocate_and_block(tmp_path: Path):
    # 1. Unit tests on compute_local_roi_drift
    base = Image.new("RGB", (486, 1080), (18, 18, 22))
    d = ImageDraw.Draw(base)
    # Draw crisp button at (100, 190) norm => (48, 205) px
    d.rectangle([28, 192, 68, 218], fill=(240, 240, 240))
    # Draw button 0 at bottom-left (127, 913) norm => (62, 986) px
    d.rectangle([38, 962, 86, 1010], fill=(90, 95, 100))
    d.ellipse([54, 976, 70, 996], fill=(250, 250, 250))

    # Case A: unrelated video region changes drastically at top-right -> local ROI at (100, 190) is PASS
    vid_change = base.copy()
    ImageDraw.Draw(vid_change).rectangle([200, 80, 470, 420], fill=(240, 80, 40))
    m_vid = compute_local_roi_drift(base, vid_change, [100, 190])
    assert m_vid["drifted"] is False and m_vid["ncc"] >= 0.99

    # Case B: uniform press-ripple brightness fade on button 0 -> high NCC => PASS
    ripple = base.copy()
    arr = np.asarray(ripple, dtype=np.int16)
    arr[940:1040, 20:110, :] = np.clip(arr[940:1040, 20:110, :] - 35, 0, 255)
    m_rip = compute_local_roi_drift(base, Image.fromarray(arr.astype(np.uint8)), [127, 913])
    assert m_rip["drifted"] is False and m_rip["ncc"] >= 0.95

    # Case C: button at (100, 190) slides up to (100, 145) -> empty dark patch at (100, 190) => BLOCK!
    shifted = Image.new("RGB", (486, 1080), (18, 18, 22))
    ImageDraw.Draw(shifted).rectangle([28, 145, 68, 171], fill=(240, 240, 240))
    m_shift = compute_local_roi_drift(base, shifted, [100, 190])
    assert m_shift["drifted"] is True and m_shift["ncc"] < 0.65

    # 2. Integration test in ScriptOrchestrator: hardcoded xy blocks on drift; dynamic exact_text re-locates!
    class _ShiftingDriver(FakeDeviceDriver):
        def __init__(self) -> None:
            super().__init__()
            self.stage = 0
            self.taps: list[tuple[int, int]] = []

        def screenshot(self) -> Image.Image:
            # Stage 0 -> base (button at y=205px); Stage >=1 -> shifted (button moved to y=158px)
            im = base if self.stage == 0 else shifted
            self.stage += 1
            return im.copy()

        def tap(self, x: int, y: int) -> None:
            self.taps.append((x, y))

    drv_xy = _ShiftingDriver()
    drv_xy.stage = 1  # Live device has ALREADY drifted to `shifted` while initial_img is stale `base`!
    settings = TocoSettings(data_dir=tmp_path / "d1", knowledge_base_dir=tmp_path / "kb", allow_sibling_dev_fallbacks=False)
    rt_xy = TocoRuntime(settings, driver=drv_xy, decision_client=AlwaysCenterDecisionClient(), session_title="roi_xy")
    try:
        rt_xy.script_runner.pre_tap_check_min_age_s = 0.0
        res_xy = rt_xy.script_runner.run_script(
            'tap(xy=[100, 190], wait="instant")',
            profile="full",
            initial_img=base,
            sleep_fn=lambda _: None,
        )
        assert res_xy["status"] == "escalated"
        assert "局部 ROI 哨兵" in str(res_xy.get("detail") or "")
        assert drv_xy.taps == [], "Must NOT blindly tap drifted hardcoded xy!"
    finally:
        rt_xy.close()

    # Dynamic exact_text target shifts before tap -> re-locates and taps NEW y (~158px instead of 205px)
    drv_dyn = _ShiftingDriver()
    drv_dyn.stage = 1  # initial_img is `base`; live capture during pre-tap check returns `shifted`!
    ocr_calls = {"n": 0}

    def _shifting_ocr(paths: list[str]):
        ocr_calls["n"] += 1
        im_in = Image.open(paths[0]).convert("RGB")
        # Detect where the white rectangle actually sits
        arr_in = np.asarray(im_in)
        ys = np.where(arr_in[:, 48, 0] > 200)[0]
        cy = float(np.mean(ys)) / 1080.0 if len(ys) else 0.19
        return (
            [{"path": paths[0], "width": 486, "height": 1080, "blocks": [{"text": "日语", "x0": 0.06, "y0": cy - 0.012, "x1": 0.14, "y1": cy + 0.012, "conf": 0.99}]}],
            1.0,
        )

    settings2 = TocoSettings(data_dir=tmp_path / "d2", knowledge_base_dir=tmp_path / "kb", allow_sibling_dev_fallbacks=False)
    rt_dyn = TocoRuntime(settings2, driver=drv_dyn, decision_client=AlwaysCenterDecisionClient(), session_title="roi_dyn")
    try:
        rt_dyn.script_runner.ocr_runner = _shifting_ocr
        rt_dyn.script_runner.pre_tap_check_min_age_s = 0.0
        res_dyn = rt_dyn.script_runner.run_script(
            'tap(exact_text="日语", wait="instant")',
            profile="full",
            initial_img=base,
            sleep_fn=lambda _: None,
        )
        assert res_dyn["status"] == "ok", res_dyn
        assert ocr_calls["n"] >= 2, "Expected dynamic re-location after ROI drift!"
        assert len(drv_dyn.taps) == 1
        # Must tap the NEW moved y (~158px), NOT the stale 205px!
        assert abs(drv_dyn.taps[0][1] - 158) <= 8, f"Tapped wrong y: {drv_dyn.taps[0]}"
    finally:
        rt_dyn.close()


def test_p0_3_ocr_text_no_intra_page_dedup_and_numeric_safe_cross_page():
    im = Image.new("RGB", (360, 800), (240, 240, 240))
    # Single page containing two similar dates + repeated "0 B" + repeated "颜色": ALL must survive!
    single_blocks = [
        {"text": "2026年10月5日", "x0": 0.1, "y0": 0.10, "x1": 0.5, "y1": 0.13},
        {"text": "2026年10月1日", "x0": 0.1, "y0": 0.20, "x1": 0.5, "y1": 0.23},
        {"text": "图片", "x0": 0.1, "y0": 0.30, "x1": 0.3, "y1": 0.33},
        {"text": "0 B", "x0": 0.7, "y0": 0.30, "x1": 0.85, "y1": 0.33},
        {"text": "游戏", "x0": 0.1, "y0": 0.40, "x1": 0.3, "y1": 0.43},
        {"text": "0 B", "x0": 0.7, "y0": 0.40, "x1": 0.85, "y1": 0.43},
        {"text": "颜色", "x0": 0.1, "y0": 0.50, "x1": 0.3, "y1": 0.53},
        {"text": "颜色", "x0": 0.1, "y0": 0.60, "x1": 0.3, "y1": 0.63},
    ]
    paras = ocr_text(
        im,
        ocr_runner=lambda ps: ([{"path": ps[0], "width": 360, "height": 800, "blocks": single_blocks}], 1.0),
    )
    assert "2026年10月5日" in paras and "2026年10月1日" in paras
    assert paras.count("颜色") == 2
    assert sum("0 B" in p for p in paras) == 2

    # Multi-page: overlapping line deduplicated, distinct date line NOT fuzzy-merged!
    multi = ocr_text(
        [im, im],
        ocr_runner=lambda ps: (
            [
                {
                    "path": ps[0],
                    "width": 360,
                    "height": 800,
                    "blocks": [
                        {"text": "更新日期 2026年10月5日", "x0": 0.1, "y0": 0.2, "x1": 0.7, "y1": 0.24},
                        {"text": "页面底部重叠段落内容完全一致", "x0": 0.1, "y0": 0.8, "x1": 0.8, "y1": 0.84},
                    ],
                },
                {
                    "path": ps[1],
                    "width": 360,
                    "height": 800,
                    "blocks": [
                        {"text": "页面底部重叠段落内容完全一致", "x0": 0.1, "y0": 0.1, "x1": 0.8, "y1": 0.14},
                        {"text": "更新日期 2026年10月1日", "x0": 0.1, "y0": 0.3, "x1": 0.7, "y1": 0.34},
                    ],
                },
            ],
            1.0,
        ),
    )
    assert multi.count("页面底部重叠段落内容完全一致") == 1
    assert "更新日期 2026年10月5日" in multi and "更新日期 2026年10月1日" in multi


def test_p0_4_longshot_ocr_uses_individual_frames_and_tiled_merge(tmp_path: Path):
    seen_path_counts: list[int] = []

    def _counting_ocr(paths: list[str]):
        seen_path_counts.append(len(paths))
        return (
            [
                {"path": p, "width": 360, "height": 800, "blocks": [{"text": f"段落_{i}", "x0": 0.1, "y0": 0.2, "x1": 0.6, "y1": 0.25}]}
                for i, p in enumerate(paths)
            ],
            1.0,
        )

    settings = TocoSettings(data_dir=tmp_path / "data", knowledge_base_dir=tmp_path / "kb", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(settings, driver=FakeDeviceDriver(), decision_client=AlwaysCenterDecisionClient(), session_title="ls_ocr")
    try:
        rt.script_runner.ocr_runner = _counting_ocr
        res = rt.script_runner.run_script(
            'with longshot("doc") as shot:\n    swipe("up", wait="instant")\nresult = ocr_text(shot)\n',
            profile="full",
            sleep_fn=lambda _: None,
        )
        assert res["status"] == "ok", res
        assert seen_path_counts and seen_path_counts[0] >= 2, f"Expected per-frame OCR, got {seen_path_counts}"
    finally:
        rt.close()

    # Tiled overlap deduplication keeps higher confidence box
    merged = _merge_tiled_blocks(
        [
            {"text": "PEP 814: frozendict", "x0": 0.1, "y0": 0.30, "x1": 0.8, "y1": 0.32, "conf": 0.82},
            {"text": "PEP 814: frozendict", "x0": 0.1, "y0": 0.302, "x1": 0.8, "y1": 0.322, "conf": 0.97},
            {"text": "PEP 810: lazy imports", "x0": 0.1, "y0": 0.50, "x1": 0.8, "y1": 0.52, "conf": 0.95},
        ]
    )
    assert len(merged) == 2
    assert merged[0]["conf"] == 0.97


def test_p0_5_p0_6_p1_1_unified_ocr_device_macros_sync_and_settings_macro(tmp_path: Path):
    # 1. Unified OCR matcher handles dark-mode low-conf single Hanzi icon prefix
    blocks = [
        {"text": "山 热门排行榜", "x0": 0.1, "y0": 0.45, "x1": 0.35, "y1": 0.50, "conf": 0.30},
        {"text": "头工具", "x0": 0.1, "y0": 0.60, "x1": 0.30, "y1": 0.65, "conf": 0.30},
        {"text": "白办公", "x0": 0.4, "y0": 0.60, "x1": 0.60, "y1": 0.65, "conf": 0.30},
    ]
    st1, pt1, _, mode1 = match_ocr_exact_blocks(blocks, "热门排行榜")
    st2, pt2, _, mode2 = match_ocr_exact_blocks(blocks, "工具")
    assert st1 == "unique" and pt1 is not None
    assert st2 == "unique" and pt2 is not None and mode2 == "low_conf_single_prefix"

    # OcrLocatorBackend shares the exact same matcher
    loc_be = OcrLocatorBackend(ocr_runner=lambda ps: ([{"path": ps[0], "width": 486, "height": 1080, "blocks": blocks}], 1.0))
    im = Image.new("RGB", (486, 1080), (15, 15, 18))
    r_loc = loc_be.locate(im, Locator(kind="ocr", ocr_text="热门排行榜"))
    assert r_loc.found is True and r_loc.point_norm is not None

    # 2. device_macros.py stays synchronized with DEFAULT_BUILTIN_MACROS & open_app always uses App Drawer
    disk_dm = (REPO_ROOT / "knowledge_base/device_macros.py").read_text(encoding="utf-8")
    for fn_name, src in DEFAULT_BUILTIN_MACROS.items():
        assert src.strip() in disk_dm, f"DEFAULT_BUILTIN_MACROS[{fn_name!r}] drifted from knowledge_base/device_macros.py!"
    assert "on_launcher and see(" not in disk_dm
    assert 'swipe("up", speed="fast", wait="navigate")' in disk_dm

    # 3. android_settings/macros.py tap_search_result matches pipe-joined "标题 | 副标题"
    msrc = (REPO_ROOT / "knowledge_base/apps/android_settings/macros.py").read_text(encoding="utf-8")
    import re as _re

    tapped: list[Any] = []

    class _Item:
        def __init__(self, text: str, xy: list[float]):
            self.text = text
            self.xy = xy

    ns = {
        "re": _re,
        "extract_items": lambda: [
            _Item("存储空间 | 搜索栏", [300, 80]),
            _Item("存储空间 | 存储空间", [300, 320]),
        ],
        "tap": lambda target=None, **kw: tapped.append((target, kw)),
    }
    exec(msrc, ns)
    assert ns["tap_search_result"]("存储空间", subtitle="存储空间") is True
    assert len(tapped) == 1 and isinstance(tapped[0][0], _Item) and tapped[0][0].xy == [300, 320]


def test_p1_2_roadbook_auto_sync_index_and_bare_coord_warning(tmp_path: Path):
    rb = RoadbookV2Manager(kb_dir=tmp_path / "kb", traces_dir=tmp_path / "traces")
    rb.save_app_roadbook(
        slug="demo_clock",
        app_name="时钟",
        index_body="# 时钟\n\n## 页面导航地图\n- `alarms`：闹钟列表\n",
    )
    res = rb.save_app_roadbook(
        slug="demo_clock",
        pages={
            "timers": {
                "title": "计时器页",
                "summary": "查看倒计时与快捷预设",
                "body": "点顶部时钟图标（约 [86, 86]）进入。",
            }
        },
    )
    assert res["ok"] is True
    assert any("硬编码坐标" in w for w in (res.get("warnings") or []))
    idx_txt = (tmp_path / "kb/apps/demo_clock/index.md").read_text(encoding="utf-8")
    assert "`timers`（计时器页）：查看倒计时与快捷预设" in idx_txt


def test_p1_3_stitch_dynamic_chrome_fallback_handles_browser_bar_hide():
    # Build a synthetic textured scrollable page (360 x 1400)
    rng = np.random.default_rng(7)
    full = np.full((1400, 360, 3), 245, dtype=np.uint8)
    for y in range(20, 1380, 26):
        c = rng.integers(30, 170, size=3, dtype=np.uint8)
        w = int(rng.integers(120, 300))
        full[y : y + 12, 24 : 24 + w] = c
    # Frame 0 (y=0..800): Chrome shows a tall 130px top translate+address bar AND a 120px bottom bar
    f0 = full[0:800].copy()
    f0[:130, :] = (32, 36, 44)
    f0[680:800, :] = (40, 44, 52)
    # Frame 1 (scrolled by 300px, y=300..1100): both Chrome bars auto-hid!
    f1 = full[300:1100].copy()
    # Frame 2 (scrolled by 600px, y=600..1400): clean scroll
    f2 = full[600:1400].copy()

    stitched, diag = stitch_screenshots([Image.fromarray(f0), Image.fromarray(f1), Image.fromarray(f2)])
    assert diag["zero_overlap_count"] == 0, f"Expected dynamic chrome fallback to match overlap, diag={diag}"
    assert stitched.size[1] < 1600, f"Duplicate frames were hard-concatenated: height={stitched.size[1]}"


def test_p1_4_mcp_inline_image_toggle_and_swipe_inferred_direction(tmp_path: Path):
    settings = TocoSettings(
        data_dir=tmp_path / "data",
        knowledge_base_dir=tmp_path / "kb",
        mcp_inline_image=False,
        allow_sibling_dev_fallbacks=False,
    )
    rt = TocoRuntime(settings, driver=FakeDeviceDriver(), decision_client=AlwaysCenterDecisionClient(), session_title="inline_off")
    server = build_mcp_server(rt)

    async def _check() -> None:
        r_obs = await server.call_tool("observe", {})
        assert len(r_obs.content) == 1, "mcp_inline_image=False should omit base64 ImageContent on observe"
        env = json.loads(r_obs.content[0].text)
        assert env["screenshot_path"] and Path(env["screenshot_path"]).exists()
        mid = env["screenshot_id"]
        # Explicit view_image(media_id) STILL returns ImageContent!
        r_view = await server.call_tool("view_image", {"media_id": mid})
        assert len(r_view.content) == 2

    try:
        asyncio.run(_check())
        # Verify swipe(start, end) infers direction='left' instead of logging 'up'
        res_sw = rt.script_runner.run_script(
            'swipe(start=[800, 446], end=[150, 446], wait="instant")',
            profile="full",
            sleep_fn=lambda _: None,
        )
        assert res_sw["status"] == "ok", res_sw
        assert any("swipe(left," in s for s in (res_sw.get("recent_steps") or [])), res_sw.get("recent_steps")
    finally:
        rt.close()
