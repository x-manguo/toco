"""Corpus-driven human touch kinematics (parse getevent samples -> bucket -> 2D similarity warp).

Pure data/math module (zero subprocess/adb imports; respects Toco HAL isolation).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
import random
import re
from typing import Iterable, Iterator, Literal

from .protocol import TOUCH_LOGICAL_MAX_X, TOUCH_LOGICAL_MAX_Y, TouchContact, TouchFrame

GestureBucket = Literal[
    "tap",
    "long_press",
    "swipe_short",
    "swipe_medium",
    "swipe_long",
    "swipe_hesitate",
    "pinch",
]

# Pixel 8a goodix_ts0 physical constants: 1080x2400 @ ~400 dpi -> ~158 px per cm
DEFAULT_SCREEN_W = 1080
DEFAULT_SCREEN_H = 2400
DEFAULT_PX_PER_001CM = 1.58  # 158 px/cm => 1.58 px per 0.01cm (matches HID Width/Height unit)

_GETEVENT_RE = re.compile(r"^\[\s*([0-9]+(?:\.[0-9]+)?)\]\s+(\S+)\s+(\S+)\s+([0-9a-fA-F]+|DOWN|UP)")


@dataclass(slots=True)
class RecordedPoint:
    t_ms: float
    x_px: float
    y_px: float
    pressure: int = 120
    major_px: int = 90
    minor_px: int = 75
    slot: int = 0


@dataclass(slots=True)
class HandGestureSample:
    bucket: GestureBucket
    direction: str  # "none" | "up" | "down" | "left" | "right" | "pinch_in" | "pinch_out"
    duration_ms: float
    distance_px: float
    screen_w: int = DEFAULT_SCREEN_W
    screen_h: int = DEFAULT_SCREEN_H
    points: list[RecordedPoint] = field(default_factory=list)
    finger_count: int = 1

    def to_json(self) -> str:
        d = {
            "bucket": self.bucket,
            "direction": self.direction,
            "duration_ms": round(self.duration_ms, 2),
            "distance_px": round(self.distance_px, 2),
            "screen_w": self.screen_w,
            "screen_h": self.screen_h,
            "finger_count": self.finger_count,
            "points": [
                [
                    round(p.t_ms, 2),
                    round(p.x_px, 1),
                    round(p.y_px, 1),
                    int(p.pressure),
                    int(p.major_px),
                    int(p.minor_px),
                    int(p.slot),
                ]
                for p in self.points
            ],
        }
        return json.dumps(d, ensure_ascii=False)

    @classmethod
    def from_json(cls, line: str) -> "HandGestureSample":
        d = json.loads(line)
        pts = [
            RecordedPoint(
                t_ms=float(row[0]),
                x_px=float(row[1]),
                y_px=float(row[2]),
                pressure=int(row[3]),
                major_px=int(row[4]),
                minor_px=int(row[5]),
                slot=int(row[6]) if len(row) > 6 else 0,
            )
            for row in d["points"]
        ]
        return cls(
            bucket=d["bucket"],
            direction=d.get("direction", "none"),
            duration_ms=float(d["duration_ms"]),
            distance_px=float(d["distance_px"]),
            screen_w=int(d.get("screen_w", DEFAULT_SCREEN_W)),
            screen_h=int(d.get("screen_h", DEFAULT_SCREEN_H)),
            points=pts,
            finger_count=int(d.get("finger_count", 1)),
        )


def classify_gesture(
    points: list[RecordedPoint],
    *,
    screen_w: int = DEFAULT_SCREEN_W,
    screen_h: int = DEFAULT_SCREEN_H,
) -> HandGestureSample | None:
    """Validate and auto-classify a single completed touch gesture from raw SYN points."""
    if len(points) < 2:
        return None
    t0 = points[0].t_ms
    norm_pts = [
        RecordedPoint(
            t_ms=max(0.0, p.t_ms - t0),
            x_px=p.x_px,
            y_px=p.y_px,
            pressure=p.pressure,
            major_px=p.major_px,
            minor_px=p.minor_px,
            slot=p.slot,
        )
        for p in points
    ]
    duration_ms = norm_pts[-1].t_ms
    if duration_ms < 12.0 or duration_ms > 8000.0:
        return None

    slots = sorted({p.slot for p in norm_pts})
    if len(slots) >= 2:
        s0_pts = [p for p in norm_pts if p.slot == slots[0]]
        s1_pts = [p for p in norm_pts if p.slot == slots[1]]
        if len(s0_pts) < 3 or len(s1_pts) < 3:
            return None
        d_start = math.hypot(s0_pts[0].x_px - s1_pts[0].x_px, s0_pts[0].y_px - s1_pts[0].y_px)
        d_end = math.hypot(s0_pts[-1].x_px - s1_pts[-1].x_px, s0_pts[-1].y_px - s1_pts[-1].y_px)
        direction = "pinch_out" if d_end >= d_start else "pinch_in"
        return HandGestureSample(
            bucket="pinch",
            direction=direction,
            duration_ms=duration_ms,
            distance_px=abs(d_end - d_start),
            screen_w=screen_w,
            screen_h=screen_h,
            points=norm_pts,
            finger_count=len(slots),
        )

    x0, y0 = norm_pts[0].x_px, norm_pts[0].y_px
    x1, y1 = norm_pts[-1].x_px, norm_pts[-1].y_px
    dx, dy = x1 - x0, y1 - y0
    net_dist = math.hypot(dx, dy)
    max_excursion = max(math.hypot(p.x_px - x0, p.y_px - y0) for p in norm_pts)
    path_len = sum(
        math.hypot(norm_pts[i].x_px - norm_pts[i - 1].x_px, norm_pts[i].y_px - norm_pts[i - 1].y_px)
        for i in range(1, len(norm_pts))
    )

    if max_excursion < 28.0:
        bucket: GestureBucket = "long_press" if duration_ms >= 260.0 else "tap"
        return HandGestureSample(
            bucket=bucket,
            direction="none",
            duration_ms=duration_ms,
            distance_px=net_dist,
            screen_w=screen_w,
            screen_h=screen_h,
            points=norm_pts,
            finger_count=1,
        )

    if abs(dx) >= abs(dy):
        direction = "right" if dx > 0 else "left"
    else:
        direction = "down" if dy > 0 else "up"

    # Detect hesitation / overshoot-and-pullback: finger traveled noticeably past final endpoint
    overshoot_px = max_excursion - net_dist
    is_hesitate = (
        net_dist >= 60.0
        and len(norm_pts) >= 12
        and (overshoot_px >= max(18.0, net_dist * 0.06) or (path_len > net_dist * 1.18 and duration_ms >= 350.0))
    )
    if is_hesitate:
        bucket = "swipe_hesitate"
    elif net_dist < 220.0:
        bucket = "swipe_short"
    elif net_dist < 620.0:
        bucket = "swipe_medium"
    else:
        bucket = "swipe_long"

    return HandGestureSample(
        bucket=bucket,
        direction=direction,
        duration_ms=duration_ms,
        distance_px=net_dist,
        screen_w=screen_w,
        screen_h=screen_h,
        points=norm_pts,
        finger_count=1,
    )


class GetEventStreamParser:
    """Stateful line-by-line parser turning Android `getevent -lt` output into HandGestureSamples."""

    def __init__(self, *, screen_w: int = DEFAULT_SCREEN_W, screen_h: int = DEFAULT_SCREEN_H) -> None:
        self.screen_w = screen_w
        self.screen_h = screen_h
        self._cur_slot = 0
        self._slot_state: dict[int, dict[str, int | float | bool]] = {}
        self._active_points: list[RecordedPoint] = []

    def _slot(self, s: int) -> dict[str, int | float | bool]:
        if s not in self._slot_state:
            self._slot_state[s] = {
                "active": False,
                "x": 0.0,
                "y": 0.0,
                "pressure": 100,
                "major": 90,
                "minor": 75,
            }
        return self._slot_state[s]

    def feed_line(self, line: str) -> HandGestureSample | None:
        m = _GETEVENT_RE.match(line.strip())
        if not m:
            return None
        ts_ms = float(m.group(1)) * 1000.0
        code = m.group(3)
        raw_val = m.group(4)

        if code == "ABS_MT_SLOT":
            self._cur_slot = int(raw_val, 16)
            return None

        st = self._slot(self._cur_slot)
        if code == "ABS_MT_TRACKING_ID":
            val = int(raw_val, 16)
            if val == 0xFFFFFFFF:
                st["active"] = False
            else:
                st["active"] = True
            return None
        if code == "ABS_MT_POSITION_X":
            st["x"] = float(int(raw_val, 16))
            return None
        if code == "ABS_MT_POSITION_Y":
            st["y"] = float(int(raw_val, 16))
            return None
        if code == "ABS_MT_PRESSURE":
            st["pressure"] = int(raw_val, 16)
            return None
        if code == "ABS_MT_TOUCH_MAJOR":
            st["major"] = int(raw_val, 16)
            return None
        if code == "ABS_MT_TOUCH_MINOR":
            st["minor"] = int(raw_val, 16)
            return None

        if code == "SYN_REPORT":
            active_slots = [s for s, info in sorted(self._slot_state.items()) if info["active"]]
            if active_slots:
                for s in active_slots:
                    info = self._slot_state[s]
                    self._active_points.append(
                        RecordedPoint(
                            t_ms=ts_ms,
                            x_px=float(info["x"]),
                            y_px=float(info["y"]),
                            pressure=int(info["pressure"]),
                            major_px=int(info["major"]),
                            minor_px=int(info["minor"]),
                            slot=s,
                        )
                    )
                return None
            if self._active_points:
                pts = self._active_points
                self._active_points = []
                return classify_gesture(pts, screen_w=self.screen_w, screen_h=self.screen_h)
        return None

    def parse_lines(self, lines: Iterable[str]) -> Iterator[HandGestureSample]:
        for line in lines:
            sample = self.feed_line(line)
            if sample is not None:
                yield sample


def _px_ellipse_to_hid(major_px: float, minor_px: float, scale: float = 1.0) -> tuple[int, int]:
    """Convert Pixel 8a touch major/minor pixels into HID 0.01cm Width/Height (clamped 16..180)."""
    w = int(round((minor_px / DEFAULT_PX_PER_001CM) * scale))
    h = int(round((major_px / DEFAULT_PX_PER_001CM) * scale))
    return max(16, min(180, w)), max(18, min(195, h))


def _interp_point_at(pts: list[RecordedPoint], t_ms: float) -> RecordedPoint:
    if t_ms <= pts[0].t_ms or len(pts) == 1:
        return pts[0]
    if t_ms >= pts[-1].t_ms:
        return pts[-1]
    lo, hi = 0, len(pts) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if pts[mid].t_ms <= t_ms:
            lo = mid
        else:
            hi = mid
    a, b = pts[lo], pts[hi]
    span = max(1e-6, b.t_ms - a.t_ms)
    alpha = (t_ms - a.t_ms) / span
    return RecordedPoint(
        t_ms=t_ms,
        x_px=a.x_px + (b.x_px - a.x_px) * alpha,
        y_px=a.y_px + (b.y_px - a.y_px) * alpha,
        pressure=int(round(a.pressure + (b.pressure - a.pressure) * alpha)),
        major_px=int(round(a.major_px + (b.major_px - a.major_px) * alpha)),
        minor_px=int(round(a.minor_px + (b.minor_px - a.minor_px) * alpha)),
        slot=a.slot,
    )


def compute_swipe_velocities(sample: HandGestureSample) -> tuple[float, float]:
    """Return (avg_speed_px_s, release_speed_px_s) for a recorded swipe sample.

    `release_speed_px_s` measures instantaneous velocity in the final ~35ms before finger lift,
    matching Android's VelocityTracker fling detection criterion.
    """
    pts = sample.points
    if len(pts) < 2:
        return 0.0, 0.0
    avg_v = sample.distance_px / max(0.015, sample.duration_ms / 1000.0)
    t_end = pts[-1].t_ms
    ref = pts[0]
    for p in reversed(pts):
        ref = p
        if t_end - p.t_ms >= 35.0:
            break
    dt_rel = max(0.010, (t_end - ref.t_ms) / 1000.0)
    rel_v = math.hypot(pts[-1].x_px - ref.x_px, pts[-1].y_px - ref.y_px) / dt_rel
    return avg_v, rel_v


class HandCorpus:
    """In-memory real human touch corpus supporting velocity-aware retrieval & 2D similarity warping."""

    def __init__(self, samples: list[HandGestureSample] | None = None, *, seed: int | None = None) -> None:
        self.samples: list[HandGestureSample] = list(samples or [])
        self._rng = random.Random(seed)
        self._by_bucket: dict[str, list[HandGestureSample]] = {}
        self._vel_cache: dict[int, tuple[float, float]] = {}
        for idx, s in enumerate(self.samples):
            self._by_bucket.setdefault(s.bucket, []).append(s)
            if s.bucket.startswith("swipe"):
                self._vel_cache[id(s)] = compute_swipe_velocities(s)

    @classmethod
    def load_jsonl(cls, path: Path, *, seed: int | None = None) -> "HandCorpus":
        samples: list[HandGestureSample] = []
        if path.is_file():
            for raw in path.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line:
                    continue
                try:
                    samples.append(HandGestureSample.from_json(line))
                except Exception:
                    continue
        return cls(samples, seed=seed)

    def counts(self) -> dict[str, int]:
        return {k: len(v) for k, v in sorted(self._by_bucket.items())}

    def has_bucket(self, bucket: str) -> bool:
        return bool(self._by_bucket.get(bucket))

    def warp_tap(
        self,
        hx: int,
        hy: int,
        *,
        hid_span_x: float = 2733.75,
        hid_span_y: float = 10800.0,
        frame_dt_ms: int = 5,
        contact_id: int = 0,
    ) -> list[TouchFrame] | None:
        pool = self._by_bucket.get("tap")
        if not pool:
            return None
        sample = self._rng.choice(pool)
        pts = sample.points
        dur = max(35.0, min(190.0, sample.duration_ms * self._rng.uniform(0.92, 1.08)))
        pad_scale = self._rng.uniform(0.92, 1.08)
        p_scale = self._rng.uniform(0.92, 1.08)
        x0, y0 = pts[0].x_px, pts[0].y_px
        sx = hid_span_x / max(1, sample.screen_w)
        sy = hid_span_y / max(1, sample.screen_h)

        steps = max(7, int(round(dur / frame_dt_ms)))
        frames: list[TouchFrame] = []
        for i in range(steps):
            t_src = (i / max(1, steps - 1)) * pts[-1].t_ms
            p = _interp_point_at(pts, t_src)
            cx = max(0, min(TOUCH_LOGICAL_MAX_X, int(round(hx + (p.x_px - x0) * sx))))
            cy = max(0, min(TOUCH_LOGICAL_MAX_Y, int(round(hy + (p.y_px - y0) * sy))))
            w_hid, h_hid = _px_ellipse_to_hid(p.major_px, p.minor_px, pad_scale)
            pres = max(16, min(255, int(round(p.pressure * p_scale))))
            frames.append(
                TouchFrame(
                    dt_ms=0 if i == 0 else frame_dt_ms,
                    contacts=[TouchContact(contact_id=contact_id, x=cx, y=cy, tip=True, in_range=True, pressure=pres, width=w_hid, height=h_hid)],
                )
            )
        last = frames[-1].contacts[0]
        frames.append(
            TouchFrame(
                dt_ms=frame_dt_ms,
                contacts=[TouchContact(contact_id=contact_id, x=last.x, y=last.y, tip=False, in_range=False, pressure=0, width=0, height=0)],
            )
        )
        return frames

    def warp_long_press(
        self,
        hx: int,
        hy: int,
        *,
        duration_ms: int = 800,
        hid_span_x: float = 2733.75,
        hid_span_y: float = 10800.0,
        contact_id: int = 0,
    ) -> list[TouchFrame] | None:
        pool = self._by_bucket.get("long_press")
        if not pool:
            return None
        sample = self._rng.choice(pool)
        pts = sample.points
        dt = 10
        steps = max(20, int(round(duration_ms / dt)))
        pad_scale = self._rng.uniform(0.92, 1.08)
        p_scale = self._rng.uniform(0.92, 1.08)
        x0, y0 = pts[0].x_px, pts[0].y_px
        sx = hid_span_x / max(1, sample.screen_w)
        sy = hid_span_y / max(1, sample.screen_h)

        frames: list[TouchFrame] = []
        for i in range(steps):
            t_src = (i / max(1, steps - 1)) * pts[-1].t_ms
            p = _interp_point_at(pts, t_src)
            cx = max(0, min(TOUCH_LOGICAL_MAX_X, int(round(hx + (p.x_px - x0) * sx))))
            cy = max(0, min(TOUCH_LOGICAL_MAX_Y, int(round(hy + (p.y_px - y0) * sy))))
            w_hid, h_hid = _px_ellipse_to_hid(p.major_px, p.minor_px, pad_scale)
            pres = max(16, min(255, int(round(p.pressure * p_scale))))
            frames.append(
                TouchFrame(
                    dt_ms=0 if i == 0 else dt,
                    contacts=[TouchContact(contact_id=contact_id, x=cx, y=cy, tip=True, in_range=True, pressure=pres, width=w_hid, height=h_hid)],
                )
            )
        last = frames[-1].contacts[0]
        frames.append(
            TouchFrame(
                dt_ms=5,
                contacts=[TouchContact(contact_id=contact_id, x=last.x, y=last.y, tip=False, in_range=False, pressure=0, width=0, height=0)],
            )
        )
        return frames

    def warp_swipe(
        self,
        hx1: int,
        hy1: int,
        hx2: int,
        hy2: int,
        *,
        duration_ms: int = 420,
        hesitate: bool = False,
        speed_profile: Literal["slow_drag", "normal", "fast_fling", "auto"] = "slow_drag",
        hid_span_x: float = 2733.75,
        hid_span_y: float = 10800.0,
        frame_dt_ms: int = 5,
        contact_id: int = 0,
    ) -> list[TouchFrame] | None:
        # Estimate equivalent phone-pixel vector and target speed for velocity-aware retrieval
        dx_px = (hx2 - hx1) * (DEFAULT_SCREEN_W / max(1.0, hid_span_x))
        dy_px = (hy2 - hy1) * (DEFAULT_SCREEN_H / max(1.0, hid_span_y))
        dist_px = math.hypot(dx_px, dy_px)
        if dist_px < 10.0:
            return None
        target_dir = ("right" if dx_px > 0 else "left") if abs(dx_px) >= abs(dy_px) else ("down" if dy_px > 0 else "up")
        target_speed = dist_px / max(0.05, float(duration_ms) / 1000.0)

        if speed_profile == "auto":
            # Only trigger fling when caller explicitly requests an ultra-short flick
            if duration_ms <= 200:
                eff_profile = "fast_fling"
            elif duration_ms <= 300:
                eff_profile = "normal"
            else:
                eff_profile = "slow_drag"
        else:
            eff_profile = speed_profile

        if hesitate and self._by_bucket.get("swipe_hesitate"):
            pool = list(self._by_bucket["swipe_hesitate"])
        else:
            pool = (
                list(self._by_bucket.get("swipe_short", []))
                + list(self._by_bucket.get("swipe_medium", []))
                + list(self._by_bucket.get("swipe_long", []))
            )
            if not pool:
                pool = list(self._by_bucket.get("swipe_hesitate", []))
        if not pool:
            return None

        def _score(s: HandGestureSample) -> float:
            avg_v, rel_v = self._vel_cache.get(id(s), compute_swipe_velocities(s))
            speed_term = 2.2 * abs(math.log((avg_v + 80.0) / (target_speed + 80.0)))
            dist_term = 1.0 * abs(math.log((s.distance_px + 25.0) / (dist_px + 25.0)))
            dir_penalty = 0.0 if s.direction == target_dir else 0.75
            rel_penalty = 0.0
            if eff_profile == "fast_fling":
                # Strongly reward high lift-off velocity so Android VelocityTracker triggers fling
                if rel_v < 1200.0:
                    rel_penalty = 2.5
                elif rel_v < 2000.0:
                    rel_penalty = 0.8
            elif eff_profile == "slow_drag":
                # Strongly reward clean braking at lift-off so list stops dead without inertial overshoot
                if rel_v > 750.0:
                    rel_penalty = 2.5
                elif rel_v > 450.0:
                    rel_penalty = 0.8
            return speed_term + dist_term + dir_penalty + rel_penalty

        ranked = sorted(pool, key=_score)
        sample = self._rng.choice(ranked[: min(3, len(ranked))])
        pts = sample.points

        # Compute 2D similarity transform in isotropic phone-pixel space, then map back to HID coords
        sx0, sy0 = pts[0].x_px, pts[0].y_px
        vx_src = pts[-1].x_px - sx0
        vy_src = pts[-1].y_px - sy0
        src_len = math.hypot(vx_src, vy_src)
        if src_len < 15.0:
            return None

        scale = dist_px / src_len
        ang_src = math.atan2(vy_src, vx_src)
        ang_dst = math.atan2(dy_px, dx_px)
        theta = ang_dst - ang_src
        cos_t, sin_t = math.cos(theta), math.sin(theta)

        px_to_hid_x = hid_span_x / DEFAULT_SCREEN_W
        px_to_hid_y = hid_span_y / DEFAULT_SCREEN_H
        pad_scale = self._rng.uniform(0.92, 1.08)
        p_scale = self._rng.uniform(0.92, 1.08)

        steps = max(14, int(round(duration_ms / frame_dt_ms)))
        frames: list[TouchFrame] = []
        for i in range(steps):
            t_src = (i / max(1, steps - 1)) * pts[-1].t_ms
            p = _interp_point_at(pts, t_src)
            rx = (p.x_px - sx0) * scale
            ry = (p.y_px - sy0) * scale
            wx = rx * cos_t - ry * sin_t
            wy = rx * sin_t + ry * cos_t
            cx = max(0, min(TOUCH_LOGICAL_MAX_X, int(round(hx1 + wx * px_to_hid_x))))
            cy = max(0, min(TOUCH_LOGICAL_MAX_Y, int(round(hy1 + wy * px_to_hid_y))))
            w_hid, h_hid = _px_ellipse_to_hid(p.major_px, p.minor_px, pad_scale)
            pres = max(16, min(255, int(round(p.pressure * p_scale))))
            frames.append(
                TouchFrame(
                    dt_ms=0 if i == 0 else frame_dt_ms,
                    contacts=[TouchContact(contact_id=contact_id, x=cx, y=cy, tip=True, in_range=True, pressure=pres, width=w_hid, height=h_hid)],
                )
            )
        last = frames[-1].contacts[0]
        frames.append(
            TouchFrame(
                dt_ms=frame_dt_ms,
                contacts=[TouchContact(contact_id=contact_id, x=last.x, y=last.y, tip=False, in_range=False, pressure=0, width=0, height=0)],
            )
        )
        return frames

    def warp_pinch(
        self,
        cx_hid: int,
        cy_hid: int,
        *,
        direction: Literal["pinch_out", "pinch_in"] = "pinch_out",
        span_scale: float = 1.0,
        duration_ms: int | None = None,
        hid_span_x: float = 2733.75,
        hid_span_y: float = 10800.0,
        frame_dt_ms: int = 5,
    ) -> list[TouchFrame] | None:
        """Replay a recorded 2-finger pinch_in / pinch_out gesture anchored around (cx_hid, cy_hid)."""
        pool = [s for s in self._by_bucket.get("pinch", []) if s.direction == direction]
        if not pool:
            return None
        sample = self._rng.choice(pool)
        slots = sorted({p.slot for p in sample.points})[:2]
        if len(slots) < 2:
            return None
        s0 = [p for p in sample.points if p.slot == slots[0]]
        s1 = [p for p in sample.points if p.slot == slots[1]]
        if len(s0) < 3 or len(s1) < 3:
            return None

        # Anchor midpoint of the 2 recorded fingers to target (cx_hid, cy_hid)
        mid_x0 = 0.5 * (s0[0].x_px + s1[0].x_px)
        mid_y0 = 0.5 * (s0[0].y_px + s1[0].y_px)
        px_to_hid_x = (hid_span_x / DEFAULT_SCREEN_W) * float(span_scale)
        px_to_hid_y = (hid_span_y / DEFAULT_SCREEN_H) * float(span_scale)
        pad_scale = self._rng.uniform(0.92, 1.08)
        p_scale = self._rng.uniform(0.92, 1.08)

        dur = float(duration_ms) if duration_ms is not None else max(180.0, min(900.0, sample.duration_ms * self._rng.uniform(0.92, 1.08)))
        t_start = max(s0[0].t_ms, s1[0].t_ms)
        t_end = min(s0[-1].t_ms, s1[-1].t_ms)
        if t_end <= t_start + 10.0:
            t_start, t_end = 0.0, max(s0[-1].t_ms, s1[-1].t_ms)

        steps = max(16, int(round(dur / frame_dt_ms)))
        frames: list[TouchFrame] = []
        for i in range(steps):
            t_src = t_start + (i / max(1, steps - 1)) * (t_end - t_start)
            p0 = _interp_point_at(s0, t_src)
            p1 = _interp_point_at(s1, t_src)
            contacts: list[TouchContact] = []
            for cid, p in ((0, p0), (1, p1)):
                hx = max(0, min(TOUCH_LOGICAL_MAX_X, int(round(cx_hid + (p.x_px - mid_x0) * px_to_hid_x))))
                hy = max(0, min(TOUCH_LOGICAL_MAX_Y, int(round(cy_hid + (p.y_px - mid_y0) * px_to_hid_y))))
                w_hid, h_hid = _px_ellipse_to_hid(p.major_px, p.minor_px, pad_scale)
                pres = max(16, min(255, int(round(p.pressure * p_scale))))
                contacts.append(TouchContact(contact_id=cid, x=hx, y=hy, tip=True, in_range=True, pressure=pres, width=w_hid, height=h_hid))
            frames.append(TouchFrame(dt_ms=0 if i == 0 else frame_dt_ms, contacts=contacts))

        # Lift both fingers cleanly (count=2, tip=False)
        last_contacts = [
            TouchContact(contact_id=c.contact_id, x=c.x, y=c.y, tip=False, in_range=False, pressure=0, width=0, height=0)
            for c in frames[-1].contacts
        ]
        frames.append(TouchFrame(dt_ms=frame_dt_ms, contacts=last_contacts))
        return frames
