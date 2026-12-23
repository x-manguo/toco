"""Unit tests for Decision-1 geometry, adaptive palettes, soft centroid, contradiction fallback, and backend."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image
import pytest

from toco.core.types import A3Spec, Locator, NotImplementedStrategyError
from toco.storage.db import RunStore
from toco.storage.media import MediaStore
from toco.tools.locate import (
    Decision1LocatorBackend,
    LocatorRegistry,
    box_center,
    compute_micro_box,
    compute_wide_strip_box,
    grid_cells,
    map_local_point,
    parse_axis_soft_index,
    parse_grid2d_soft_point,
    pick_adaptive_grid_palette,
    render_adaptive_grid,
    render_wide_strip_with_roi,
    should_trigger_contradiction_fallback,
    zoom_viewport_step,
)
from toco.tools.recorder import RunRecorder


class ScriptedDecisionClient:
    """Deterministic DecisionClient returning queued responses."""

    def __init__(self, responses: list[dict[str, Any]]):
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(payload)
        if not self.responses:
            raise AssertionError("Unexpected extra Decision-1 API call")
        return self.responses.pop(0)

    def health_probe(self) -> dict[str, Any]:
        return {"ok": True}


def test_zoom_3stage_viewport_and_edge_clamping():
    size = (1080, 2400)
    vp0 = [0, 0, 1080, 2400]
    vp1 = zoom_viewport_step(vp0, 2, 3, "r01c01", 0.25, size)
    assert vp1 == [0, 0, 675, 1000]

    vp2 = zoom_viewport_step(vp1, 3, 3, "r03c03", 0.25, size)
    assert vp2 == [394, 584, 731, 1083]
    cells3 = grid_cells((vp2[2] - vp2[0], vp2[3] - vp2[1]), 5, 5)
    pt = map_local_point(box_center(cells3[12]["bounds"]), vp2)
    assert vp2[0] <= pt[0] <= vp2[2] and vp2[1] <= pt[1] <= vp2[3]

    vp_br = zoom_viewport_step(vp0, 2, 3, "r03c02", 0.25, size)
    assert vp_br[2] == 1080 and vp_br[3] == 2400


def test_micro_box_and_wide_strip_clamping():
    size = (1080, 2400)
    bg = Image.new("RGB", size, (30, 30, 30))
    for seed in ([20, 30], [1060, 2370], [140, 1200]):
        mbox = compute_micro_box(size, seed, crop_size=350)
        assert mbox[2] - mbox[0] == 350 and mbox[3] - mbox[1] == 350
        assert 0 <= mbox[0] < mbox[2] <= size[0]
        assert 0 <= mbox[1] < mbox[3] <= size[1]
        sbox = compute_wide_strip_box(size, mbox, strip_height=640)
        assert sbox[0] == 0 and sbox[2] == size[0]
        assert sbox[1] <= mbox[1] and sbox[3] >= mbox[3]
        strip_img, got_sbox = render_wide_strip_with_roi(bg, mbox, strip_height=640)
        assert got_sbox == sbox
        assert strip_img.size == (1080, sbox[3] - sbox[1])


def test_adaptive_palettes_and_soft_decoders():
    assert pick_adaptive_grid_palette(Image.new("RGB", (60, 60), (15, 15, 18)))["name"] == "dark_default"
    assert pick_adaptive_grid_palette(Image.new("RGB", (60, 60), (245, 246, 250)))["name"] == "light_surface"
    assert pick_adaptive_grid_palette(Image.new("RGB", (60, 60), (240, 80, 30)))["name"] == "warm_bg_cool_grid"
    assert pick_adaptive_grid_palette(Image.new("RGB", (60, 60), (30, 140, 240)))["name"] == "cool_bg_warm_grid"

    # Anti-split-vote: P(none)=0.364 must NOT beat P(r2)+P(r3)=0.614
    ans_split = {"choice": "none", "probabilities": {"r1": 0.022, "r2": 0.250, "r3": 0.364, "none": 0.364}}
    frac, idx, _, pn = parse_axis_soft_index(ans_split, "r", 3, none_cutoff=0.50)
    assert idx == 3
    assert abs(pn - 0.364) < 1e-3
    assert frac is not None and 0.65 < frac < 0.75

    # True absent abstains cleanly
    frac_abs, idx_abs, _, _ = parse_axis_soft_index({"choice": "none", "probabilities": {"r1": 0.22, "none": 0.78}}, "r", 3)
    assert frac_abs is None and idx_abs is None

    # 2D soft centroid on symmetric 4-cell straddle
    pt, best_i, _, _ = parse_grid2d_soft_point(
        {"choice": "g4", "probabilities": {"g4": 0.36, "g5": 0.34, "g1": 0.15, "g2": 0.15}},
        [0, 0, 300, 300],
        cols=3,
        rows=3,
    )
    assert best_i == 4 and pt is not None
    assert 90 <= pt[0] <= 110 and 110 <= pt[1] <= 130

    img_n, _ = render_adaptive_grid(Image.new("RGB", (400, 400), (245, 245, 245)), [50, 50, 330, 330], 3, 3, target_size=560, numbered_cells=True)
    assert img_n.size == (580, 580)

    # Contradiction guard truth table
    assert should_trigger_contradiction_fallback(0.88, True, None) is True
    assert should_trigger_contradiction_fallback(0.30, True, None) is False
    assert should_trigger_contradiction_fallback(0.88, False, None) is False
    assert should_trigger_contradiction_fallback(0.88, True, [500, 600]) is False


def test_decision1_backend_2stage_happy_path_and_logging(tmp_path: Path):
    client = ScriptedDecisionClient(
        [
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 120.0,
                "response": {
                    "usage": {"total_input_tokens": 900},
                    "answers": {
                        "visible": {"noul": 0.94, "confidence": 0.94},
                        "col": {"choice": "c3", "probabilities": {"c3": 0.9, "none": 0.05}},
                        "row": {"choice": "r6", "probabilities": {"r6": 0.85, "none": 0.05}},
                    },
                },
            },
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 150.0,
                "response": {
                    "usage": {"total_input_tokens": 1800},
                    "answers": {
                        "visible": {"noul": 0.96, "confidence": 0.96},
                        "col": {"choice": "c4", "probabilities": {"c4": 0.92, "none": 0.02}},
                        "row": {"choice": "r4", "probabilities": {"r4": 0.91, "none": 0.02}},
                    },
                },
            },
        ]
    )
    store = RunStore(tmp_path / "toco.db")
    media = MediaStore(tmp_path / "media")
    sess_id, root_id = store.create_session("test_d1")
    recorder = RunRecorder(store, sess_id, root_id)
    reg = LocatorRegistry(Decision1LocatorBackend(client))

    img = Image.new("RGB", (1080, 2400), (240, 240, 245))
    loc = Locator(
        kind="vision",
        a3=A3Spec(visual_appearance="蓝色「保存」按钮", relative_anchor="屏幕正中央"),
    )
    res = reg.locate(img, loc, recorder=recorder, media=media)
    assert res.found is True
    assert res.api_calls == 2
    assert res.input_tokens == 2700
    assert res.point_px is not None and 520 <= res.point_px[0] <= 560 and 1180 <= res.point_px[1] <= 1220
    assert "crosshair_preview_id" in res.artifacts
    assert "stage1_grid_id" in res.artifacts
    assert "stage2_grid_id" in res.artifacts

    # Check RunRecord tree recorded locate -> S1 + S2
    top = store.inspect_run(root_id, mode="children")
    assert len(top["children"]) == 1
    loc_node = top["children"][0]
    assert loc_node["name"] == "locate.vision"
    assert loc_node["child_count"] == 2
    sub = store.inspect_run(loc_node["run_id"], mode="children")
    assert [c["name"] for c in sub["children"]] == ["d1.stage1_ortho_5x11", "d1.stage2_adaptive_ortho7"]
    totals = store.get_session_totals(sess_id)
    assert totals["model_calls"] == 2 and totals["input_tokens"] == 2700
    store.close()


def test_decision1_contradiction_fallback_recovers_point():
    # S1 confident (vis=0.88), S2 abstains (none=0.90) -> triggers 3-stage 2D zoom fallback
    client = ScriptedDecisionClient(
        [
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 100.0,
                "response": {
                    "usage": {"total_input_tokens": 900},
                    "answers": {
                        "visible": {"noul": 0.88, "confidence": 0.88},
                        "col": {"choice": "c2", "probabilities": {"c2": 0.85, "none": 0.05}},
                        "row": {"choice": "r3", "probabilities": {"r3": 0.82, "none": 0.05}},
                    },
                },
            },
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 120.0,
                "response": {
                    "usage": {"total_input_tokens": 1700},
                    "answers": {
                        "visible": {"noul": 0.05, "confidence": 0.90},
                        "col": {"choice": "none", "probabilities": {"none": 0.92}},
                        "row": {"choice": "none", "probabilities": {"none": 0.92}},
                    },
                },
            },
            # Fallback zoom 3-stage: 2x3 -> 3x3 -> 5x5
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 100.0,
                "response": {
                    "usage": {"total_input_tokens": 800},
                    "answers": {
                        "visible": {"noul": 0.91, "confidence": 0.91},
                        "select": {"choice": "r01c01", "confidence": 0.89},
                    },
                },
            },
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 100.0,
                "response": {
                    "usage": {"total_input_tokens": 900},
                    "answers": {
                        "visible": {"noul": 0.92, "confidence": 0.92},
                        "select": {"choice": "r02c02", "confidence": 0.90},
                    },
                },
            },
            {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 100.0,
                "response": {
                    "usage": {"total_input_tokens": 900},
                    "answers": {
                        "visible": {"noul": 0.93, "confidence": 0.93},
                        "select": {"choice": "r03c03", "confidence": 0.91},
                    },
                },
            },
        ]
    )
    reg = LocatorRegistry(Decision1LocatorBackend(client))
    img = Image.new("RGB", (1080, 2400), (20, 20, 20))
    res = reg.locate(img, Locator(kind="vision", instruction="左上角返回箭头"))
    assert res.found is True
    assert res.api_calls == 5
    assert res.trace["contradiction_fallback_triggered"] is True
    assert "fallback_zoom3" in res.trace
    assert res.point_px is not None


def test_ocr_backend_works_and_local_model_removed():
    from pydantic import ValidationError
    from toco.tools.locate import OcrLocatorBackend

    def fake_ocr(paths: list[str]):
        return (
            [
                {
                    "path": paths[0],
                    "width": 1080,
                    "height": 2400,
                    "blocks": [
                        {"text": "设置", "x0": 0.40, "y0": 0.20, "x1": 0.60, "y1": 0.24, "conf": 0.99},
                    ],
                }
            ],
            5.0,
        )

    client = ScriptedDecisionClient([])
    reg = LocatorRegistry(
        Decision1LocatorBackend(client),
        ocr_backend=OcrLocatorBackend(ocr_runner=fake_ocr),
    )
    img = Image.new("RGB", (1080, 2400), (0, 0, 0))

    res = reg.locate(img, Locator(kind="ocr", ocr_text="设置"))
    assert res.found is True
    assert res.backend == "local_ocr"
    assert res.api_calls == 0
    assert res.point_norm is not None and 495.0 <= res.point_norm[0] <= 505.0

    with pytest.raises(ValidationError):
        Locator(kind="local_model", instruction="齿轮图标")  # type: ignore[arg-type]
