"""Unit tests for M1 streaming touch (`touch_down`, `touch_move`, `move_until`, `touch_up`) & bracket bisection."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image

from tests.test_tools_e2e import FakeDeviceDriver
from toco.config import TocoSettings
from toco.core.types import DeviceBusyError, DeviceCapability, DeviceError, DeviceIdentity, Locator
from toco.runtime.controller import TocoRuntime
from toco.tools.stream_touch import compute_1d_next_target, resolve_5way_relation, resolve_coupling_sign


class StreamingFakeDriver(FakeDeviceDriver):
    """Fake driver simulating a non-linear variable-gain horizontal slider & active touch stream."""

    def __init__(self, target_norm: float = 0.68):
        super().__init__(change_screen_on_action=True)
        self.target_norm = target_norm
        self._active: dict[str, Any] | None = None
        self.touch_events: list[tuple[str, int, int]] = []
        self.rail_left = 119.0
        self.rail_width = 842.0

    def identity(self) -> DeviceIdentity:
        ident = super().identity()
        ident.capabilities.append(DeviceCapability.STREAM_TOUCH)
        return ident

    def active_touch(self) -> dict[str, Any] | None:
        return dict(self._active) if self._active else None

    def touch_down(self, x_px: int, y_px: int, *, ttl_ms: int = 15000) -> str:
        if self._active is not None:
            raise DeviceBusyError("touch already active")
        tid = "fake_touch_1"
        self._active = {"touch_id": tid, "x_px": x_px, "y_px": y_px, "move_count": 0, "ttl_ms": ttl_ms, "held_ms": 0.0}
        self.touch_events.append(("DOWN", x_px, y_px))
        return tid

    def touch_move(self, touch_id: str, x_px: int, y_px: int, *, steps: int = 3, step_delay_ms: int = 25) -> None:
        if self._active is None or self._active["touch_id"] != touch_id:
            raise DeviceError("no active touch")
        self._active["x_px"] = x_px
        self._active["y_px"] = y_px
        self._active["move_count"] += steps
        self.touch_events.append(("MOVE", x_px, y_px))

    def touch_move_path(
        self,
        touch_id: str,
        points_px: list[tuple[int, int]],
        *,
        steps_per_segment: int = 4,
        step_delay_ms: int = 22,
    ) -> None:
        if self._active is None or self._active["touch_id"] != touch_id:
            raise DeviceError("no active touch")
        for x_px, y_px in points_px:
            self._active["x_px"] = x_px
            self._active["y_px"] = y_px
            self._active["move_count"] += steps_per_segment
            self.touch_events.append(("MOVE_WP", x_px, y_px))

    def touch_up(self, touch_id: str | None = None, *, cancel: bool = False) -> dict[str, Any]:
        if self._active is None:
            raise DeviceError("no active touch")
        if touch_id is not None and self._active["touch_id"] != touch_id:
            raise DeviceError("touch_id mismatch")
        info = dict(self._active, action="CANCEL" if cancel else "UP")
        self.touch_events.append((info["action"], info["x_px"], info["y_px"]))
        self._active = None
        return info

    def current_cursor_norm(self) -> float:
        x = self._active["x_px"] if self._active else (self.touch_events[-1][1] if self.touch_events else self.rail_left)
        t = max(0.0, min(1.0, (x - self.rail_left) / self.rail_width))
        # Non-linear quadratic gain curve: u = 0.30*t + 0.70*t^2
        return 0.30 * t + 0.70 * t * t


class NonLinearSliderOracleClient:
    """Simulates Decision-1 visual alignment judgments against StreamingFakeDriver's quadratic curve."""

    def __init__(self, driver: StreamingFakeDriver):
        self.driver = driver

    def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        cur_u = self.driver.current_cursor_norm()
        diff = cur_u - self.driver.target_norm
        if abs(diff) <= 0.015:
            rel, done = "aligned", 0.92
        elif diff < -0.08:
            rel, done = "far_neg", 0.08
        elif diff < 0:
            rel, done = "slight_neg", 0.30
        elif diff > 0.08:
            rel, done = "far_pos", 0.08
        else:
            rel, done = "slight_pos", 0.30
        return {
            "api_ok": True,
            "http_status": 200,
            "latency_ms": 15.0,
            "response": {
                "usage": {"total_input_tokens": 500},
                "answers": {
                    "relation": {"choice": rel, "confidence": 0.9, "probabilities": {rel: 0.9}},
                    "done": {"noul": done, "confidence": 0.9},
                },
            },
        }

    def health_probe(self) -> dict[str, Any]:
        return {"ok": True}


def test_bracket_bisection_math_converges_monotonically():
    # March right until overshoot, then binary search inside [lo, hi]
    p1, lo, hi, done = compute_1d_next_target("far_neg", cur_pos=100, lo_bound=None, hi_bound=None, base_far_step=150, base_slight_step=40, min_step=12)
    assert p1 == 250 and lo == 100 and hi is None and done is False

    # Overshoot at 250 -> now bracketed [100, 250] -> jumps to exact midpoint 175
    p2, lo, hi, done = compute_1d_next_target("slight_pos", cur_pos=250, lo_bound=lo, hi_bound=hi, base_far_step=150, base_slight_step=40, min_step=12)
    assert p2 == 175.0 and lo == 100 and hi == 250 and done is False

    # Narrow bracket [170, 182] (span=12 <= 16) -> jumps to 176 and signals bracket_converged=True!
    p3, lo, hi, done = compute_1d_next_target("slight_pos", cur_pos=182, lo_bound=170, hi_bound=200, base_far_step=150, base_slight_step=40, min_step=12, bracket_tol=16.0)
    assert p3 == 176.0 and done is True


def test_streaming_touch_lifecycle_and_nonlinear_move_until(tmp_path: Path):
    driver = StreamingFakeDriver(target_norm=0.68)
    oracle = NonLinearSliderOracleClient(driver)
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(settings, driver=driver, decision_client=oracle, session_title="stream_unit")
    try:
        # 1. touch_down keeps finger held
        td = rt.actions.touch_down(Locator(kind="coord", x=110, y=720), hold_wait_s=0.0, ttl_ms=10000)
        assert td.ok and td.data["finger_held"] is True
        tid = td.data["touch_id"]

        # Duplicate touch_down while active must fail cleanly (no double-down corruption)
        td_dup = rt.actions.touch_down(Locator(kind="coord", x=200, y=720), hold_wait_s=0.0)
        assert td_dup.ok is False and td_dup.error_code == "device_busy"

        # 2. move_until(release=False) converges on quadratic curve and KEEPS finger held for L3 inspection
        mu = rt.actions.move_until(
            tid,
            goal="align cyan cursor to green target",
            axis="horizontal",
            step_norm=160.0,
            max_iters=10,
            release=False,
            wait_after_move_s=0.0,
        )
        assert mu.ok is True and mu.data["converged"] is True
        assert mu.data["finger_held"] is True and mu.data["released"] is False
        assert abs(driver.current_cursor_norm() - 0.68) <= 0.03

        # 3. Manual fine touch_move + touch_up completes gesture
        tm = rt.actions.touch_move(tid, dx_norm=2.0, dy_norm=0.0, wait_after_s=0.0)
        assert tm.ok and tm.data["finger_held"] is True

        tu = rt.actions.touch_up(tid, wait_after_s=0.0)
        assert tu.ok and tu.data["finger_held"] is False
        assert driver.active_touch() is None

        # 4. Second run with watch_box_norm paired zoom + release=True auto-releases on convergence
        td2 = rt.actions.touch_down(Locator(kind="coord", x=110, y=720), hold_wait_s=0.0)
        mu2 = rt.actions.move_until(
            td2.data["touch_id"],
            goal="align cyan cursor",
            axis="horizontal",
            watch_box_norm=[120.0, 350.0, 880.0, 560.0],
            step_norm=160.0,
            max_iters=10,
            release=True,
            wait_after_move_s=0.0,
        )
        assert mu2.ok is True and mu2.data["released"] is True and mu2.data["finger_held"] is False
        assert driver.active_touch() is None
    finally:
        rt.close()


def test_cross_modal_auto_coupling_and_inverted_flip(tmp_path: Path):
    # Verify all 4 combinations of (initial_state, probe_dir, probe_effect) -> coupling
    assert resolve_coupling_sign("far_neg", +1.0, "closer_or_reached") == 1.0
    assert resolve_coupling_sign("far_neg", +1.0, "farther") == -1.0
    assert resolve_coupling_sign("far_pos", +1.0, "farther") == 1.0
    assert resolve_coupling_sign("far_pos", +1.0, "closer_or_reached") == -1.0

    # Simulate an INVERTED cross-modal rotation control: starting right-of-center (x=720 -> +25 deg),
    # moving right increases angle (+37 deg, farther!), moving left rotates toward 0 deg target (x=480).
    class InvertedRotateOracle:
        def __init__(self, drv: StreamingFakeDriver):
            self.drv = drv
            self.last_angle: float | None = None

        def _angle(self) -> float:
            x = self.drv.active_touch()["x_px"] if self.drv.active_touch() else 480
            return (x - 480.0) * 0.1  # positive right of 480, negative left of 480

        def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
            qs = payload["questions"]
            ang = self._angle()
            if "probe_effect" in qs:
                eff = "farther" if (self.last_angle is not None and abs(ang) > abs(self.last_angle)) else "closer_or_reached"
                return {
                    "api_ok": True,
                    "http_status": 200,
                    "latency_ms": 10.0,
                    "response": {
                        "usage": {"total_input_tokens": 400},
                        "answers": {"probe_effect": {"choice": eff, "confidence": 0.9, "probabilities": {eff: 0.9}}},
                    },
                }
            self.last_angle = ang
            if abs(ang) <= 3.0:
                rel, done = "aligned", 0.92
            elif ang < -10.0:
                rel, done = "far_neg", 0.08
            elif ang < 0.0:
                rel, done = "slight_neg", 0.25
            elif ang > 10.0:
                rel, done = "far_pos", 0.08
            else:
                rel, done = "slight_pos", 0.25
            return {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 12.0,
                "response": {
                    "usage": {"total_input_tokens": 500},
                    "answers": {
                        "relation": {"choice": rel, "confidence": 0.9, "probabilities": {rel: 0.9}},
                        "done": {"noul": done, "confidence": 0.9},
                    },
                },
            }

        def health_probe(self) -> dict[str, Any]:
            return {"ok": True}

    driver = StreamingFakeDriver()
    oracle = InvertedRotateOracle(driver)
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(settings, driver=driver, decision_client=oracle, session_title="cross_modal_unit")
    try:
        td = rt.actions.touch_down(Locator(kind="coord", x=720, y=620), hold_wait_s=0.0)
        mu = rt.actions.move_until(
            td.data["touch_id"],
            goal="level rotating frame to 0 deg",
            axis="horizontal",
            advance_direction="auto",
            visual_mode="rotation",
            step_norm=130.0,
            slight_step_norm=36.0,
            probe_step_norm=70.0,
            max_iters=10,
            release=True,
            wait_after_move_s=0.0,
        )
        assert mu.ok is True
        assert mu.data["probe"]["effect"] == "farther"
        assert mu.data["probe"]["flipped"] is True
        assert mu.data["resolved_direction"] == "left"
        assert mu.data["released"] is True
        assert abs(oracle._angle()) <= 4.0
    finally:
        rt.close()


def test_resolve_5way_relation_aggregates_side_mass():
    # Split probability across far_neg + slight_neg (0.5385) must beat single larger slight_pos (0.2784)
    probs = {
        "far_neg": 0.2666,
        "slight_neg": 0.2719,
        "aligned": 0.0317,
        "slight_pos": 0.2784,
        "far_pos": 0.1514,
    }
    rel, conf = resolve_5way_relation(probs, "slight_pos", 0.2784)
    assert rel == "slight_neg"
    assert conf == 0.5385

    # Missing probabilities falls back gracefully
    rel2, conf2 = resolve_5way_relation({}, "far_pos", 0.88)
    assert rel2 == "far_pos" and conf2 == 0.88


def test_touch_move_multi_waypoint_path_and_final_locator(tmp_path: Path):
    driver = StreamingFakeDriver()
    oracle = NonLinearSliderOracleClient(driver)
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(settings, driver=driver, decision_client=oracle, session_title="waypoints_unit")
    try:
        td = rt.actions.touch_down(Locator(kind="coord", x=190, y=835), hold_wait_s=0.0, ttl_ms=15000)
        assert td.ok
        tid = td.data["touch_id"]

        # Multi-turn obstacle-avoiding waypoints + final coord locator chained in one held path
        tm = rt.actions.touch_move(
            tid,
            waypoints=[[603, 835], [603, 698], [810, 698], [810, 425]],
            locator=Locator(kind="coord", x=810, y=290),
            steps=5,
            wait_after_s=0.0,
        )
        assert tm.ok and tm.data["finger_held"] is True
        assert len(tm.data["waypoints_executed"]) == 5
        wp_events = [e for e in driver.touch_events if e[0] == "MOVE_WP"]
        assert len(wp_events) == 5
        # Verify final point matches locator (810/1000 * 1080 = 875, 290/1000 * 2400 = 696)
        assert abs(wp_events[-1][1] - 875) <= 2 and abs(wp_events[-1][2] - 696) <= 2

        tu = rt.actions.touch_up(tid, wait_after_s=0.0)
        assert tu.ok and driver.active_touch() is None
    finally:
        rt.close()


def test_freeform_natural_language_conditions_and_post_probe_anchor(tmp_path: Path):
    # Pure planner-authored under/aligned/over conditions (NO visual_mode), plus a deliberately noisy
    # initial state0 that flips after probe detects `farther` -> post-probe high-SNR anchor must rescue!
    class NoisyInitFreeformOracle:
        def __init__(self, drv: StreamingFakeDriver):
            self.drv = drv
            self.seen_criteria: list[dict[str, str]] = []
            self.calls = 0
            self.last_angle: float | None = None

        def _angle(self) -> float:
            x = self.drv.active_touch()["x_px"] if self.drv.active_touch() else 480
            return (x - 480.0) * 0.1  # target at x=480 (0 deg); starts at x=720 (+24 deg)

        def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
            qs = payload["questions"]
            ang = self._angle()
            if "probe_effect" in qs:
                eff = "farther" if (self.last_angle is not None and abs(ang) > abs(self.last_angle)) else "closer_or_reached"
                return {
                    "api_ok": True,
                    "http_status": 200,
                    "latency_ms": 10.0,
                    "response": {
                        "usage": {"total_input_tokens": 400},
                        "answers": {"probe_effect": {"choice": eff, "confidence": 0.95, "probabilities": {eff: 0.95}}},
                    },
                }
            self.seen_criteria.append(dict(qs["relation"]["criteria"]))
            self.calls += 1
            if self.calls == 1:
                self.last_angle = ang
                # Deliberately emit wrong-side noisy state0 on call #1!
                return {
                    "api_ok": True,
                    "http_status": 200,
                    "latency_ms": 10.0,
                    "response": {
                        "usage": {"total_input_tokens": 450},
                        "answers": {
                            "relation": {"choice": "slight_pos", "confidence": 0.55, "probabilities": {"slight_pos": 0.55, "slight_neg": 0.45}},
                            "done": {"noul": 0.12, "confidence": 0.9},
                        },
                    },
                }
            # True visual state: positive angle -> `*_neg` (our custom under_condition = clockwise!)
            if abs(ang) <= 3.0:
                rel, done = "aligned", 0.93
            elif ang > 10.0:
                rel, done = "far_neg", 0.08
            elif ang > 0.0:
                rel, done = "slight_neg", 0.25
            elif ang < -10.0:
                rel, done = "far_pos", 0.08
            else:
                rel, done = "slight_pos", 0.25
            return {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 12.0,
                "response": {
                    "usage": {"total_input_tokens": 450},
                    "answers": {
                        "relation": {"choice": rel, "confidence": 0.9, "probabilities": {rel: 0.9}},
                        "done": {"noul": done, "confidence": 0.9},
                    },
                },
            }

        def health_probe(self) -> dict[str, Any]:
            return {"ok": True}

    driver = StreamingFakeDriver()
    oracle = NoisyInitFreeformOracle(driver)
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(settings, driver=driver, decision_client=oracle, session_title="freeform_unit")
    try:
        td = rt.actions.touch_down(Locator(kind="coord", x=720, y=620), hold_wait_s=0.0)
        mu = rt.actions.move_until(
            td.data["touch_id"],
            goal="把液面高度调到红色警戒线",
            axis="horizontal",
            advance_direction="auto",
            under_condition="红色指针顺时针偏高",
            aligned_condition="红色指针与绿线完全重合",
            over_condition="红色指针逆时针偏低",
            step_norm=130.0,
            slight_step_norm=36.0,
            probe_step_norm=70.0,
            max_iters=10,
            release=True,
            wait_after_move_s=0.0,
        )
        assert mu.ok is True
        assert mu.data["visual_mode"] == "custom"
        assert mu.data["probe"]["anchor_state"] == "far_neg"
        assert mu.data["resolved_direction"] == "left"
        assert mu.data["released"] is True
        assert abs(oracle._angle()) <= 4.0
        assert oracle.seen_criteria and "红色指针顺时针偏高" in oracle.seen_criteria[0]["far_neg"]
        assert "红色指针与绿线完全重合" in oracle.seen_criteria[0]["aligned"]
        assert "红色指针逆时针偏低" in oracle.seen_criteria[0]["far_pos"]
    finally:
        rt.close()


def test_move_until_free_custom_aligned_condition_and_roi_zoom(tmp_path: Path):
    captured: list[dict[str, Any]] = []

    class FreeArriveOracle:
        def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
            captured.append(payload)
            return {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 10.0,
                "response": {
                    "usage": {"total_input_tokens": 300},
                    "answers": {"arrived": {"noul": 0.91, "confidence": 0.95}},
                },
            }

        def health_probe(self) -> dict[str, Any]:
            return {"ok": True}

    driver = StreamingFakeDriver()
    oracle = FreeArriveOracle()
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(settings, driver=driver, decision_client=oracle, session_title="free_align_unit")
    try:
        td = rt.actions.touch_down(Locator(kind="coord", x=810, y=425), hold_wait_s=0.0)
        mu = rt.actions.move_until(
            td.data["touch_id"],
            goal="将图标滑入学习文件夹",
            axis="free",
            target_locator=Locator(kind="coord", x=810, y=290),
            aligned_condition="图标已悬停在绿色学习文件夹上并出现高亮边框",
            release=False,
            wait_after_move_s=0.0,
        )
        assert mu.ok is True and mu.data["finger_held"] is True
        assert len(captured) == 1
        assert "图标已悬停在绿色学习文件夹上并出现高亮边框" in captured[0]["questions"]["arrived"]["instructions"]
        # Paired ROI overview + high-res crop -> 2 image blocks in input!
        img_blocks = [b for b in captured[0]["input"] if b.get("type") == "image"]
        assert len(img_blocks) == 2
        rt.actions.touch_up(td.data["touch_id"], wait_after_s=0.0)
    finally:
        rt.close()
