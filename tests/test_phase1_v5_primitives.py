"""Phase 1 v5.2 primitive unit tests (extract_items, wait_settle, direct_coord guards, stitch, pinch HAL)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw
import pytest

from toco.core.types import NotImplementedStrategyError
from toco.devices.base import DeviceDriver
from toco.tools.direct_coord import locate_direct_coord
from toco.tools.extract_items import (
    ExtractedItem,
    ItemDeduper,
    build_candidate_edges,
    decision_ask,
    decision_choose,
    decision_filter,
    decision_pick_images,
    distill,
    extract_items,
    ocr_text,
)
from toco.tools.stitch import stitch_screenshots
from toco.tools.wait_settle import compute_masked_change, resolve_wait_spec, wait_and_settle


class _StubDecisionClient:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(payload)
        answers = self.handler(payload)
        return {
            "api_ok": True,
            "http_status": 200,
            "latency_ms": 12.0,
            "response": {"answers": answers, "usage": {"total_input_tokens": 500}},
        }

    def health_probe(self) -> dict[str, Any]:
        return {"ok": True}


def _make_textured_page(seed: int, *, w: int = 360, h: int = 720, header_rgb=(245, 245, 245)) -> Image.Image:
    rng = np.random.default_rng(seed)
    arr = np.full((h, w, 3), 255, dtype=np.uint8)
    arr[:90, :, :] = header_rgb
    for y in range(110, h - 50, 28):
        col = rng.integers(30, 210, size=(3,), dtype=np.uint8)
        arr[y : y + 16, 30 : w - 30, :] = col
    return Image.fromarray(arr, mode="RGB")


def test_extract_items_union_find_and_dual_access():
    blocks = [
        {"text": "搜索", "x0": 0.80, "y0": 0.05, "x1": 0.95, "y1": 0.08},          # B01 non-item
        {"text": "特仑苏纯牛奶", "x0": 0.05, "y0": 0.25, "x1": 0.45, "y1": 0.30},  # B02 card 1
        {"text": "¥49.9", "x0": 0.05, "y0": 0.32, "x1": 0.20, "y1": 0.36},        # B03 card 1
        {"text": "伊利金典", "x0": 0.55, "y0": 0.25, "x1": 0.95, "y1": 0.30},     # B04 card 2
        {"text": "¥52.0", "x0": 0.55, "y0": 0.32, "x1": 0.72, "y1": 0.36},        # B05 card 2
        {"text": "残缺底卡", "x0": 0.05, "y0": 0.95, "x1": 0.45, "y1": 0.99},     # B06 bottom-clipped
    ]

    def fake_ocr(paths: list[str]):
        return ([{"path": paths[0], "width": 360, "height": 720, "blocks": blocks}], 10.0)

    edges = build_candidate_edges(blocks)

    def handler(payload):
        ans = {}
        for qid in payload["questions"]:
            if qid == "n_0":
                ans[qid] = {"noul": 0.05}
            elif qid.startswith("n_"):
                ans[qid] = {"noul": 0.95}
            elif qid.startswith("e_"):
                e_idx = int(qid.split("_")[1])
                a, b, _ = edges[e_idx]
                same = (a, b) in {(1, 2), (3, 4)}
                ans[qid] = {"noul": 0.92 if same else 0.08}
        return ans

    client = _StubDecisionClient(handler)
    img = _make_textured_page(1)
    items, meta = extract_items(client, img, ocr_runner=fake_ocr, skip_bottom_clipped=True)

    assert meta["api_ok"] is True
    assert meta["deferred_clipped"] == 1
    assert len(items) == 2
    assert isinstance(items[0], ExtractedItem)
    assert "特仑苏纯牛奶" in items[0].text and "¥49.9" in items[0].text
    assert items[0].xy == items[0]["xy"]
    assert "伊利金典" in items[1]["text"] and "¥52.0" in items[1]["text"]


def test_item_deduper_cross_page_scroll_and_text_fallback():
    base_canvas = _make_textured_page(42, w=360, h=1100)
    page0 = base_canvas.crop((0, 0, 360, 720))
    page1 = base_canvas.crop((0, 260, 360, 980))

    dedup = ItemDeduper()
    it0_a = ExtractedItem(id=1, text="特仑苏纯牛奶250ml*16盒 ¥49.9", bbox=[40, 200, 460, 320], xy=[250, 260])
    it0_b = ExtractedItem(id=2, text="蒙牛纯牛奶24盒整箱 ¥54.9", bbox=[40, 500, 460, 620], xy=[250, 560])
    new0, m0 = dedup.filter_new(page0, [it0_a, it0_b])
    assert len(new0) == 2
    assert m0["dedup_skipped"] == 0

    # On page1 (scrolled down 260px -> ~361 norm units), it0_b moved up to y_norm ~199, plus a brand-new card
    it1_dup = ExtractedItem(id=1, text="蒙牛纯牛奶24盒整箱 ¥54.9", bbox=[40, 140, 460, 260], xy=[250, 200])
    it1_new = ExtractedItem(id=2, text="光明优倍鲜牛奶950ml ¥29.9", bbox=[40, 540, 460, 660], xy=[250, 600])
    new1, m1 = dedup.filter_new(page1, [it1_dup, it1_new])
    assert len(new1) == 1
    assert "光明优倍" in new1[0].text
    assert m1["dedup_skipped"] == 1


def test_ocr_text_and_decision_primitives_and_polymorphic_distill():
    def fake_ocr(paths: list[str]):
        return (
            [
                {
                    "path": paths[0],
                    "width": 360,
                    "height": 720,
                    "blocks": [
                        {"text": "特仑苏 250ml*16盒", "x0": 0.05, "y0": 0.10, "x1": 0.70, "y1": 0.14},
                        {"text": "¥49.9", "x0": 0.75, "y0": 0.10, "x1": 0.92, "y1": 0.14},
                        {"text": "价格说明免责声明", "x0": 0.05, "y0": 0.40, "x1": 0.60, "y1": 0.44},
                    ],
                },
                {
                    "path": paths[1],
                    "width": 360,
                    "height": 720,
                    "blocks": [
                        {"text": "价格说明免责声明", "x0": 0.05, "y0": 0.10, "x1": 0.60, "y1": 0.14},
                        {"text": "保质期6个月 2026年11月产", "x0": 0.05, "y0": 0.30, "x1": 0.80, "y1": 0.34},
                    ],
                },
            ],
            15.0,
        )

    img1 = _make_textured_page(1)
    img2 = _make_textured_page(2)
    paras = ocr_text([img1, img2], ocr_runner=fake_ocr)
    assert paras == ["特仑苏 250ml*16盒 ¥49.9", "价格说明免责声明", "保质期6个月 2026年11月产"]

    # decision_filter + decision_pick_images (including >9 multi-collage split) + distill
    def handler(payload):
        ans = {}
        for qid, q in payload["questions"].items():
            if qid.startswith("f_"):
                idx = int(qid.split("_")[1])
                ans[qid] = {"noul": 0.90 if idx != 1 else 0.10}
            elif qid == "keep":
                ans[qid] = {"noul": 0.85}
            elif qid == "ans":
                ans[qid] = {"noul": 0.88}
            elif qid == "pick":
                ans[qid] = {"choice": "c1", "confidence": 0.91}
        return ans

    client = _StubDecisionClient(handler)
    kept, _ = decision_filter(client, paras, "保留规格价格保质期，排除免责声明")
    assert len(kept) == 2 and "免责声明" not in " ".join(kept)

    # 11 images -> 2 collages (9 + 2)
    many_imgs = [_make_textured_page(i, w=180, h=320) for i in range(11)]
    pick_res = decision_pick_images(client, many_imgs, "关键价格图", max_images=None, collage=True)
    assert len(pick_res["picked_indices"]) == 11
    assert len(pick_res["collages"]) == 2

    yes, sc, _ = decision_ask(client, "是否加载完成？", frame=img1)
    assert yes is True and sc == 0.88

    ch, conf, _ = decision_choose(client, "选标签", ["综合", "销量", "价格"])
    assert ch == "销量" and conf == 0.91

    # Polymorphic distill on pure strings (no OCR needed!)
    d_str = distill(client, ["特仑苏 ¥49.9", "免责声明", "保质期6个月"], "价格和保质期")
    assert d_str["kept_paragraph_count"] == 2
    assert d_str["picked_image_indices"] == []

    # Polymorphic distill on images (default pick_images=False skips wasted image-pick RTTs)
    d_img_text_only = distill(client, [img1, img2], "价格和保质期", ocr_runner=fake_ocr)
    assert d_img_text_only["kept_paragraph_count"] == 2
    assert d_img_text_only["picked_image_indices"] == []
    assert d_img_text_only["collages"] == []

    # Explicit pick_images=True runs visual selection and packs collage
    d_img = distill(client, [img1, img2], "价格和保质期", pick_images=True, ocr_runner=fake_ocr)
    assert d_img["kept_paragraph_count"] == 2
    assert len(d_img["picked_image_indices"]) == 2
    assert len(d_img["collages"]) == 1


def test_wait_settle_presets_and_early_convergence():
    assert resolve_wait_spec("instant").min_s == 0.4
    assert resolve_wait_spec("navigate").max_s == 2.0
    assert resolve_wait_spec("load").max_s == 5.0
    assert resolve_wait_spec("launch").max_s == 8.0
    assert resolve_wait_spec(1.25).min_s == 1.25

    img_loading = _make_textured_page(10)
    img_stable = _make_textured_page(20)
    seq = [img_loading, img_stable, img_stable]
    idx = {"i": 0}
    clock = {"t": 0.0}

    def fake_shot():
        im = seq[min(idx["i"], len(seq) - 1)]
        idx["i"] += 1
        return im

    def fake_sleep(s: float):
        clock["t"] += s

    final_img, meta = wait_and_settle(
        "load",
        screenshot_fn=fake_shot,
        sleep_fn=fake_sleep,
        now_fn=lambda: clock["t"],
    )
    assert final_img is not None
    assert meta["settled"] is True
    assert meta["polls"] == 2
    assert meta["elapsed_s"] < 5.0  # settled early without hitting max_s!

    chg_same = compute_masked_change(img_stable, img_stable)
    chg_diff = compute_masked_change(img_loading, img_stable)
    assert chg_same["changed"] is False
    assert chg_diff["changed"] is True


def test_direct_coord_extra_questions_and_flat_plateau_skip():
    img = _make_textured_page(5, w=360, h=720)

    def handler(payload):
        # Wide unimodal X plateau (5 bins sharing mass ~0.88 -> local_mass<0.72, wide_mass>=0.85) + razor-sharp Y
        x_probs = {f"{i:02d}": 0.001 for i in range(50)}
        for i in range(18, 28):
            x_probs[f"{i:02d}"] = 0.095
        y_probs = {f"{i:02d}": 0.001 for i in range(50)}
        y_probs["25"] = 0.90
        return {
            "target_exist": {"noul": 0.96},
            "target_x": {"choice": "22", "confidence": 0.20, "probabilities": x_probs},
            "target_y": {"choice": "25", "confidence": 0.90, "probabilities": y_probs},
            "popup_present": {"noul": 0.02},
            "popup_kind": {"choice": "none", "confidence": 0.98},
            "guard_error_page": {"noul": 0.04},
            "guard_watch_deal": {"noul": 0.91},
        }

    client = _StubDecisionClient(handler)
    res = locate_direct_coord(
        client,
        img,
        "设置里的「网络和互联网」整行按钮",
        extra_questions={
            "guard_error_page": {"type": "noul", "instructions": "当前是否断网白屏？"},
            "guard_watch_deal": {"type": "noul", "instructions": "是否出现低价神价？"},
        },
    )
    assert res["route"] == "TAP_DIRECT"
    assert res["refined"] is False  # Flat unimodal X plateau skipped redundant refine!
    assert len(client.calls) == 1
    assert res["extra_answers"]["guard_error_page"]["score"] == 0.04
    assert res["extra_answers"]["guard_watch_deal"]["score"] == 0.91


def test_stitch_2frame_header_transition_fallback_and_pil_input():
    # Build tall synthetic scrollable content; Frame 0 has transparent/colored header, Frame 1 has white sticky header
    full = _make_textured_page(99, w=300, h=1000)
    f0 = full.crop((0, 0, 300, 600)).copy()
    f1 = full.crop((0, 220, 300, 820)).copy()
    # Make Frame 0 top 75px dark transparent vs Frame 1 top 75px pure white -> triggers top=0 transition!
    ImageDraw.Draw(f0).rectangle([0, 0, 300, 75], fill=(30, 30, 40))
    ImageDraw.Draw(f1).rectangle([0, 0, 300, 75], fill=(255, 255, 255))

    stitched, diag = stitch_screenshots([f0, f1])
    assert diag["zero_overlap_count"] == 0
    assert diag["overlaps"][0] > 200
    assert stitched.size[0] == 300
    assert stitched.size[1] < 1000  # deduplicated overlap!


def test_stitch_robust_to_floating_pip_video_and_promo_bar():
    # Simulate e-commerce live-stream PIP mini-video changing every frame on right side (x=72%..95%)
    # plus a floating yellow promo bar near the bottom of the viewport
    full = _make_textured_page(123, w=360, h=1500)
    f0 = full.crop((0, 0, 360, 720)).copy()
    f1 = full.crop((0, 260, 360, 980)).copy()
    f2 = full.crop((0, 520, 360, 1240)).copy()
    for idx, (fr, col) in enumerate([(f0, (20, 200, 40)), (f1, (220, 40, 30)), (f2, (30, 60, 230))]):
        # Sticky top/bottom chrome
        ImageDraw.Draw(fr).rectangle([0, 0, 360, 80], fill=(250, 250, 250))
        ImageDraw.Draw(fr).rectangle([0, 650, 360, 720], fill=(245, 245, 245))
        # Dynamic floating PIP live video window covering right 2 bands!
        ImageDraw.Draw(fr).rectangle([255, 200, 345, 390], fill=col)
        # Dynamic floating thin promo banner on Frame 0 only
        if idx == 0:
            ImageDraw.Draw(fr).rectangle([10, 610, 350, 645], fill=(255, 225, 90))

    stitched, diag = stitch_screenshots([f0, f1, f2])
    assert diag["zero_overlap_count"] == 0
    assert all(250 <= ov <= 420 for ov in diag["overlaps"])
    assert stitched.size[1] < 1300  # accurately deduplicated, NOT naive concat!


def test_hal_pinch_default_raises_not_implemented():
    class _MinimalDriver(DeviceDriver):
        def identity(self): ...
        def screenshot(self): ...
        def foreground_app(self): return {}
        def tap(self, x_px, y_px): ...
        def long_press(self, x_px, y_px, duration_ms=800): ...
        def swipe(self, x1_px, y1_px, x2_px, y2_px, duration_ms=350): ...
        def press_key(self, key): ...
        def paste(self): ...
        def select_all_and_delete(self): ...
        def set_clipboard(self, text): return {"ok": True}
        def check_health(self): return {"ok": True}

    drv = _MinimalDriver()
    with pytest.raises(NotImplementedStrategyError):
        drv.pinch(500, 1000, action="zoom_in")
