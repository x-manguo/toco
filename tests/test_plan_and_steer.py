"""Unit tests for streaming touch Layer 1 & Layer 2:
- Layer 1: `touch_move` 8-direction + bounded `toward`, `tap(verify_target=True)`
- Layer 2: `move_until(axis='steer')` 8-direction x 3-step pilot & `blocked` bailout
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.test_stream_touch import StreamingFakeDriver
from toco.config import TocoSettings
from toco.core.types import Locator
from toco.runtime.controller import TocoRuntime
from toco.tools.stream_touch import compute_directional_target_px, compute_toward_target_px


def test_directional_and_toward_pixel_geometry():
    # Cardinal & diagonal 8-direction pixel moves
    assert compute_directional_target_px(500, 1000, (1080, 2400), direction="right", distance_px=200) == (700, 1000)
    assert compute_directional_target_px(500, 1000, (1080, 2400), direction="up", distance_px=150) == (500, 850)
    nx, ny = compute_directional_target_px(500, 1000, (1080, 2400), direction="up_right", distance_px=100)
    assert abs(nx - 571) <= 1 and abs(ny - 929) <= 1

    # Bounded `toward` stops cleanly along line and NEVER overshoots past goal
    tx, ty = compute_toward_target_px(200, 1000, 200, 400, (1080, 2400), distance_px=250)
    assert (tx, ty) == (200, 750)
    tx2, ty2 = compute_toward_target_px(200, 500, 200, 400, (1080, 2400), distance_px=250)
    assert (tx2, ty2) == (200, 400)


def test_layer1_touch_move_direction_and_toward_and_verify_target(tmp_path: Path):
    class VerifyClient:
        def __init__(self, score: float = 0.90):
            self.score = score
            self.calls = 0

        def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
            self.calls += 1
            qs = payload["questions"]
            if "answer" in qs and qs["answer"]["type"] == "choice":
                first_key = next(iter(qs["answer"]["criteria"].keys()))
                return {
                    "api_ok": True,
                    "http_status": 200,
                    "latency_ms": 10.0,
                    "response": {
                        "usage": {"total_input_tokens": 300},
                        "answers": {"answer": {"choice": first_key, "confidence": 0.92, "probabilities": {first_key: 0.92}}},
                    },
                }
            return {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 10.0,
                "response": {
                    "usage": {"total_input_tokens": 350},
                    "answers": {"answer": {"noul": self.score, "confidence": 0.95}},
                },
            }

        def health_probe(self) -> dict[str, Any]:
            return {"ok": True}

    driver = StreamingFakeDriver()
    client = VerifyClient(score=0.88)
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(settings, driver=driver, decision_client=client, session_title="layer1_unit")
    try:
        # 1. tap(verify_target=True) passes when score >= 0.65
        t_ok = rt.actions.tap(Locator(kind="coord", x=500, y=500), verify_target=True, wait_after_s=0.0)
        assert t_ok.ok and t_ok.data["verification"]["verified"] is True
        assert len(driver.taps) == 1

        # 3. tap(verify_target=True) CANCELS tap when Decision-1 rejects crosshair!
        client.score = 0.15
        t_rej = rt.actions.tap(Locator(kind="coord", x=500, y=500), verify_target=True, wait_after_s=0.0)
        assert t_rej.ok is False and t_rej.error_code == "target_verification_failed"
        assert len(driver.taps) == 1  # Driver tap was NOT executed!

        # 4. touch_move direction + toward bounded step
        td = rt.actions.touch_down(Locator(kind="coord", x=200, y=800), hold_wait_s=0.0)
        tid = td.data["touch_id"]
        m1 = rt.actions.touch_move(tid, direction="right", distance_px=200, wait_after_s=0.0)
        assert m1.ok and m1.data["point_px"][0] == int(round(0.2 * 1080)) + 200
        m2 = rt.actions.touch_move(tid, toward=[800, 200], distance_px=300, wait_after_s=0.0)
        assert m2.ok and m2.data["finger_held"] is True
        rt.actions.touch_up(tid, wait_after_s=0.0)
    finally:
        rt.close()


def test_steer_8dir_pilot_converges_and_handles_blocked(tmp_path: Path):
    class SteerSequenceOracle:
        def __init__(self, seq: list[tuple[str, str, float]]):
            self.seq = list(seq)
            self.idx = 0

        def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
            d, s, arr = self.seq[min(self.idx, len(self.seq) - 1)]
            self.idx += 1
            return {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 10.0,
                "response": {
                    "usage": {"total_input_tokens": 500},
                    "answers": {
                        "direction": {"choice": d, "confidence": 0.9, "probabilities": {d: 0.9}},
                        "step_size": {"choice": s, "confidence": 0.85, "probabilities": {s: 0.85}},
                        "arrived_check": {"noul": arr, "confidence": 0.9},
                    },
                },
            }

        def health_probe(self) -> dict[str, Any]:
            return {"ok": True}

    # Happy convergence: right(large) -> up(medium) -> arrived
    driver = StreamingFakeDriver()
    oracle = SteerSequenceOracle([("right", "large", 0.10), ("up", "medium", 0.25), ("arrived", "small", 0.90)])
    settings = TocoSettings(data_dir=tmp_path / "data1", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(settings, driver=driver, decision_client=oracle, session_title="steer_ok")
    try:
        td = rt.actions.touch_down(Locator(kind="coord", x=200, y=800), hold_wait_s=0.0)
        mu = rt.actions.move_until(
            td.data["touch_id"],
            goal="move to target",
            axis="steer",
            step_sizes_px={"large": 200, "medium": 100, "small": 40},
            max_iters=6,
            release=False,
            wait_after_move_s=0.0,
        )
        assert mu.ok is True and mu.data["stop_reason"] == "arrived" and mu.data["finger_held"] is True
        assert mu.data["iterations"] == 3
        rt.actions.touch_up(td.data["touch_id"], wait_after_s=0.0)
    finally:
        rt.close()

    # Blocked bailout keeps finger held and stops immediately
    driver2 = StreamingFakeDriver()
    oracle2 = SteerSequenceOracle([("right", "large", 0.10), ("blocked", "small", 0.05)])
    settings2 = TocoSettings(data_dir=tmp_path / "data2", allow_sibling_dev_fallbacks=False)
    rt2 = TocoRuntime(settings2, driver=driver2, decision_client=oracle2, session_title="steer_blk")
    try:
        td2 = rt2.actions.touch_down(Locator(kind="coord", x=200, y=800), hold_wait_s=0.0)
        mu2 = rt2.actions.move_until(
            td2.data["touch_id"],
            goal="move to target",
            axis="steer",
            max_iters=6,
            release=False,
            wait_after_move_s=0.0,
        )
        assert mu2.ok is False and mu2.data["stop_reason"] == "blocked" and mu2.data["finger_held"] is True
        assert mu2.data["iterations"] == 2
        rt2.actions.touch_up(td2.data["touch_id"], wait_after_s=0.0)
    finally:
        rt2.close()
