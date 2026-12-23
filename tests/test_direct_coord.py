"""Unit tests for Direct 0-1000 Coordinate Grounding (`direct_coord.py`) & `ScriptOrchestrator` integration."""
from __future__ import annotations

from pathlib import Path

from PIL import Image

from tests.test_v3_orchestration import _FakeDriver, _StubDecisionClient, _choice, _noul
from toco.config import TocoSettings
from toco.runtime.controller import TocoRuntime
from toco.tools.direct_coord import decode_axis_distribution, locate_direct_coord, make_axis_bins


def test_peak_anchored_decoder_avoids_bimodal_midpoint_trap() -> None:
    _, centers, keys = make_axis_bins(50)
    probs = {"19": 0.15, "20": 0.45, "21": 0.15, "45": 0.25}
    d = decode_axis_distribution(probs, keys, centers)
    assert abs(d["coord"] - 410.0) <= 5.0
    assert abs(d["local_mass"] - 0.75) < 1e-4
    assert d["global_std"] > 150.0
    assert d["uncertain"] is True


def test_direct_coord_confident_single_shot_skips_refine() -> None:
    img = Image.new("RGB", (1080, 2400), (255, 255, 255))
    calls = []

    def responder(payload, call_no):
        calls.append(payload)
        return {
            "target_exist": _noul(0.98),
            "target_x": {"choice": "40", "confidence": 0.65, "probabilities": {"39": 0.15, "40": 0.65, "41": 0.20}},
            "target_y": {"choice": "04", "confidence": 0.70, "probabilities": {"03": 0.10, "04": 0.70, "05": 0.20}},
            "precondition_ok": _noul(0.97),
            "popup_present": _noul(0.01),
            "popup_kind": _choice("none", 0.99),
        }

    client = _StubDecisionClient(responder)
    res = locate_direct_coord(client, img, "点击搜索框清空按钮", precondition="已输入关键词", auto_refine=True)
    assert res["route"] == "TAP_DIRECT"
    assert res["refined"] is False
    assert len(calls) == 1
    assert 808.0 <= res["point_norm"][0] <= 814.0
    assert 89.0 <= res["point_norm"][1] <= 95.0


def test_direct_coord_uncertainty_triggers_zoom_crop_refinement() -> None:
    img = Image.new("RGB", (1000, 2000), (240, 240, 240))

    def responder(payload, call_no):
        if call_no == 1:
            return {
                "target_exist": _noul(0.96),
                "target_x": {"choice": "20", "confidence": 0.45, "probabilities": {"20": 0.55, "45": 0.45}},
                "target_y": {"choice": "25", "confidence": 0.90, "probabilities": {"25": 0.90, "26": 0.10}},
                "popup_present": _noul(0.01),
                "popup_kind": _choice("none", 0.99),
            }
        return {
            "r_exist": _noul(0.99),
            "r_x": {"choice": "37", "confidence": 0.95, "probabilities": {"37": 1.0}},
            "r_y": {"choice": "12", "confidence": 0.95, "probabilities": {"12": 1.0}},
        }

    client = _StubDecisionClient(responder)
    res = locate_direct_coord(client, img, "极小目标", auto_refine=True, refine_roi_frac=0.40)
    assert res["route"] == "TAP_DIRECT"
    assert res["refined"] is True
    assert len(client.calls) == 2
    assert abs(res["point_norm"][0] - 510.0) <= 3.0
    assert abs(res["point_norm"][1] - 410.0) <= 3.0


def test_script_runner_direct_coord_popup_dismiss_and_tap(tmp_path: Path) -> None:
    f0 = Image.new("RGB", (1000, 2000), (230, 230, 230))
    f1 = Image.new("RGB", (1000, 2000), (255, 255, 255))
    f2 = Image.new("RGB", (1000, 2000), (210, 250, 210))

    def responder(payload, call_no):
        if call_no == 1:
            return {
                "target_exist": _noul(0.1),
                "target_x": _choice("25", 0.5),
                "target_y": _choice("25", 0.5),
                "precondition_ok": _noul(0.1),
                "popup_present": _noul(0.95),
                "popup_kind": _choice("ad_or_noise", 0.95),
            }
        if call_no == 2:
            return {
                "target_exist": _noul(0.96),
                "target_x": {"choice": "45", "confidence": 0.95, "probabilities": {"45": 1.0}},
                "target_y": {"choice": "10", "confidence": 0.95, "probabilities": {"10": 1.0}},
            }
        return {
            "target_exist": _noul(0.99),
            "target_x": {"choice": "46", "confidence": 0.95, "probabilities": {"46": 1.0}},
            "target_y": {"choice": "04", "confidence": 0.95, "probabilities": {"04": 1.0}},
            "precondition_ok": _noul(0.98),
            "popup_present": _noul(0.01),
            "popup_kind": _choice("none", 0.99),
        }

    drv = _FakeDriver([f0, f1, f2])
    client = _StubDecisionClient(responder)
    settings = TocoSettings(data_dir=tmp_path / "data_dc", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(settings, driver=drv, decision_client=client, session_title="dc_test")

    res = rt.script_runner.run_script(
        'tap(intent="点击右上角提交搜索按钮", require="搜索框已显示关键词", wait=0)',
        summary="popup dismiss and tap",
        profile="full",
        sleep_fn=lambda _: None,
    )
    assert res["status"] == "ok"
    assert len(drv.taps) == 2
    assert abs(drv.taps[0][0] - 910) <= 3 and abs(drv.taps[0][1] - 420) <= 3
    assert abs(drv.taps[1][0] - 930) <= 3 and abs(drv.taps[1][1] - 180) <= 3
    rt.close()
