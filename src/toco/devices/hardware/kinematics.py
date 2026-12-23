"""Human-like biomechanical kinematics engine (Mac-side trajectory compiler for ESP32-S3).

Stage 1: Minimum-Jerk + asymmetric finger-pad pressure/ellipse envelope + OU micro-tremor
         + optional hesitation/overshoot + natural 4-step human modifier-key timing.
Stage 2: Drop-in support for recorded human getevent corpus warping (zero firmware changes).
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import random
from typing import Literal, Sequence

from .corpus import HandCorpus
from .protocol import KeyEvent, KeyKind, TouchContact, TouchFrame

# Standard USB HID Keyboard Usage IDs (Page 0x07)
HID_MOD_LCTRL = 0x01
HID_MOD_LSHIFT = 0x02
HID_MOD_LALT = 0x04
HID_MOD_LGUI = 0x08

HID_KEY_CODES: dict[str, int] = {
    "a": 0x04, "b": 0x05, "c": 0x06, "d": 0x07, "e": 0x08, "f": 0x09,
    "g": 0x0A, "h": 0x0B, "i": 0x0C, "j": 0x0D, "k": 0x0E, "l": 0x0F,
    "m": 0x10, "n": 0x11, "o": 0x12, "p": 0x13, "q": 0x14, "r": 0x15,
    "s": 0x16, "t": 0x17, "u": 0x18, "v": 0x19, "w": 0x1A, "x": 0x1B,
    "y": 0x1C, "z": 0x1D,
    "1": 0x1E, "2": 0x1F, "3": 0x20, "4": 0x21, "5": 0x22,
    "6": 0x23, "7": 0x24, "8": 0x25, "9": 0x26, "0": 0x27,
    "enter": 0x28, "return": 0x28,
    "esc": 0x29, "escape": 0x29,
    "backspace": 0x2A, "delete": 0x2A, "del": 0x2A,
    "tab": 0x2B,
    "space": 0x2C,
    "right": 0x4F, "left": 0x50, "down": 0x51, "up": 0x52,
    "paste": 0x7D,
}

# Consumer Control 16-bit Usages (Page 0x0C, Report ID 2)
CONSUMER_CODES: dict[str, int] = {
    "home": 0x0223,        # AC Home -> Android KEYCODE_HOME
    "back": 0x0224,        # AC Back -> Android KEYCODE_BACK
    "volume_up": 0x00E9,   # KEYCODE_VOLUME_UP
    "volume_down": 0x00EA, # KEYCODE_VOLUME_DOWN
    "mute": 0x00E2,
    "play_pause": 0x00CD,
    "power": 0x0030,
}

# System Control 8-bit Usages (Generic Desktop Page 0x01, Usage 0x80, Report ID 3)
SYSCTRL_CODES: dict[str, int] = {
    "system_power_down": 0x81,  # KEY_POWER
    "system_sleep": 0x82,       # KEY_SLEEP (idempotent screen-off)
    "sleep": 0x82,
    "system_wake_up": 0x83,     # KEY_WAKEUP (143) -> KEYCODE_WAKEUP (idempotent screen-on!)
    "wakeup": 0x83,
    "wake": 0x83,
}


def _min_jerk(u: float) -> float:
    """Minimum-Jerk S-curve: s(u) = 10u^3 - 15u^4 + 6u^5."""
    u = max(0.0, min(1.0, u))
    return u * u * u * (10.0 + u * (-15.0 + 6.0 * u))


def _pad_envelope(u: float) -> float:
    """Asymmetric finger-pad contact envelope: fast rise (0..0.28), soft plateau, quick lift."""
    u = max(0.0, min(1.0, u))
    if u < 0.28:
        t = u / 0.28
        return 0.35 + 0.65 * math.sin(t * math.pi * 0.5)
    if u < 0.78:
        return 1.0 - 0.08 * ((u - 0.28) / 0.50)
    t = (u - 0.78) / 0.22
    return max(0.18, 0.92 * math.cos(t * math.pi * 0.5))


class KinematicsEngine:
    """Compiles high-level touch/keyboard intents into 200Hz ESP32 micro-frame streams."""

    def __init__(
        self,
        *,
        frame_dt_ms: int = 5,
        seed: int | None = None,
        corpus: HandCorpus | None = None,
        corpus_path: Path | None = None,
        hid_span_x: float = 2733.75,
        hid_span_y: float = 10800.0,
    ) -> None:
        self.frame_dt_ms = max(4, min(10, int(frame_dt_ms)))
        self._rng = random.Random(seed)
        self.hid_span_x = float(hid_span_x)
        self.hid_span_y = float(hid_span_y)
        if corpus is not None:
            self.corpus: HandCorpus | None = corpus
        else:
            path = corpus_path
            if path is None:
                env_p = os.environ.get("TOCO_HAND_CORPUS_PATH", "").strip()
                if env_p:
                    path = Path(env_p).expanduser().resolve()
                else:
                    default_p = Path(__file__).resolve().parents[4] / "data" / "hand_corpus.jsonl"
                    if default_p.is_file():
                        path = default_p
            self.corpus = HandCorpus.load_jsonl(path, seed=seed) if (path and path.is_file()) else None

    def _base_pad(self) -> tuple[int, int, int]:
        """Sample natural per-gesture peak pressure and finger-pad ellipse width/height (0.01cm)."""
        pressure = int(self._rng.uniform(118, 152))
        width = int(self._rng.uniform(52, 66))   # ~0.52..0.66 cm
        height = int(width * self._rng.uniform(1.08, 1.24))
        return pressure, width, height

    def build_tap(
        self,
        hx: int,
        hy: int,
        *,
        style: str = "normal",
        contact_id: int = 0,
    ) -> list[TouchFrame]:
        if self.corpus is not None:
            warped = self.corpus.warp_tap(
                hx,
                hy,
                hid_span_x=self.hid_span_x,
                hid_span_y=self.hid_span_y,
                frame_dt_ms=self.frame_dt_ms,
                contact_id=contact_id,
            )
            if warped is not None:
                return warped
        if style == "quick":
            dwell_ms = int(self._rng.uniform(45, 70))
        elif style == "firm":
            dwell_ms = int(self._rng.uniform(95, 135))
        else:
            dwell_ms = int(self._rng.uniform(60, 105))

        steps = max(8, dwell_ms // self.frame_dt_ms)
        peak_p, peak_w, peak_h = self._base_pad()
        # Subtle finger-pad micro-roll (1..6 HID units ~ 0.2..1.2 px)
        roll_dx = self._rng.uniform(-5.0, 5.0)
        roll_dy = self._rng.uniform(-5.0, 5.0)

        frames: list[TouchFrame] = []
        for i in range(steps):
            u = i / max(1, steps - 1)
            env = _pad_envelope(u)
            cx = int(round(hx + roll_dx * u + self._rng.uniform(-1.0, 1.0)))
            cy = int(round(hy + roll_dy * u + self._rng.uniform(-1.0, 1.0)))
            frames.append(
                TouchFrame(
                    dt_ms=0 if i == 0 else self.frame_dt_ms,
                    contacts=[
                        TouchContact(
                            contact_id=contact_id,
                            x=cx,
                            y=cy,
                            tip=True,
                            in_range=True,
                            pressure=max(18, int(round(peak_p * env))),
                            width=max(20, int(round(peak_w * env))),
                            height=max(22, int(round(peak_h * env))),
                        )
                    ],
                )
            )
        # Explicit tip=0 release frame (count=1 so Linux hid-multitouch closes the slot cleanly)
        last_c = frames[-1].contacts[0]
        frames.append(
            TouchFrame(
                dt_ms=self.frame_dt_ms,
                contacts=[
                    TouchContact(
                        contact_id=contact_id,
                        x=last_c.x,
                        y=last_c.y,
                        tip=False,
                        in_range=False,
                        pressure=0,
                        width=0,
                        height=0,
                    )
                ],
            )
        )
        return frames

    def build_long_press(
        self,
        hx: int,
        hy: int,
        *,
        duration_ms: int = 800,
        contact_id: int = 0,
    ) -> list[TouchFrame]:
        if self.corpus is not None:
            warped = self.corpus.warp_long_press(
                hx,
                hy,
                duration_ms=duration_ms,
                hid_span_x=self.hid_span_x,
                hid_span_y=self.hid_span_y,
                contact_id=contact_id,
            )
            if warped is not None:
                return warped
        duration_ms = max(250, min(5000, int(duration_ms)))
        dt = 10  # 100Hz during steady press keeps frame count well inside Ring Buffer
        steps = max(20, duration_ms // dt)
        peak_p, peak_w, peak_h = self._base_pad()
        jx = jy = jp = 0.0

        frames: list[TouchFrame] = []
        for i in range(steps):
            u = i / max(1, steps - 1)
            if u < 0.08:
                env = 0.4 + 0.6 * (u / 0.08)
            elif u > 0.94:
                env = max(0.2, 1.0 - (u - 0.94) / 0.06 * 0.75)
            else:
                env = 1.0
            jx = max(-4.0, min(4.0, jx * 0.85 + self._rng.uniform(-1.2, 1.2)))
            jy = max(-4.0, min(4.0, jy * 0.85 + self._rng.uniform(-1.2, 1.2)))
            jp = max(-6.0, min(6.0, jp * 0.85 + self._rng.uniform(-2.0, 2.0)))
            frames.append(
                TouchFrame(
                    dt_ms=0 if i == 0 else dt,
                    contacts=[
                        TouchContact(
                            contact_id=contact_id,
                            x=int(round(hx + jx)),
                            y=int(round(hy + jy)),
                            tip=True,
                            in_range=True,
                            pressure=max(20, int(round(peak_p * env + jp))),
                            width=max(24, int(round(peak_w * env))),
                            height=max(26, int(round(peak_h * env))),
                        )
                    ],
                )
            )
        last_c = frames[-1].contacts[0]
        frames.append(
            TouchFrame(
                dt_ms=self.frame_dt_ms,
                contacts=[
                    TouchContact(
                        contact_id=contact_id,
                        x=last_c.x,
                        y=last_c.y,
                        tip=False,
                        in_range=False,
                        pressure=0,
                        width=0,
                        height=0,
                    )
                ],
            )
        )
        return frames

    def build_swipe(
        self,
        hx1: int,
        hy1: int,
        hx2: int,
        hy2: int,
        *,
        duration_ms: int = 420,
        hesitate: bool = False,
        speed_profile: Literal["slow_drag", "normal", "fast_fling", "auto"] = "slow_drag",
        contact_id: int = 0,
    ) -> list[TouchFrame]:
        if self.corpus is not None:
            warped = self.corpus.warp_swipe(
                hx1,
                hy1,
                hx2,
                hy2,
                duration_ms=duration_ms,
                hesitate=hesitate,
                speed_profile=speed_profile,
                hid_span_x=self.hid_span_x,
                hid_span_y=self.hid_span_y,
                frame_dt_ms=self.frame_dt_ms,
                contact_id=contact_id,
            )
            if warped is not None:
                return warped
        duration_ms = max(90, min(3000, int(duration_ms)))
        steps = max(14, duration_ms // self.frame_dt_ms)
        dx = float(hx2 - hx1)
        dy = float(hy2 - hy1)
        dist = math.hypot(dx, dy)
        # Subtle perpendicular natural thumb/finger arc (1.5%..4% of distance)
        if dist > 1.0:
            nx, ny = -dy / dist, dx / dist
        else:
            nx, ny = 0.0, 0.0
        arc_amp = dist * self._rng.uniform(0.015, 0.04) * self._rng.choice([-1.0, 1.0])
        peak_p, peak_w, peak_h = self._base_pad()

        ou_x = ou_y = 0.0
        frames: list[TouchFrame] = []
        for i in range(steps):
            u = i / max(1, steps - 1)
            s = _min_jerk(u)
            if hesitate and u > 0.72:
                # Overshoot +3.5% around u=0.84, then pull back smoothly to 1.0
                ov = math.sin(((u - 0.72) / 0.28) * math.pi) * 0.038
                s = min(1.06, s + ov)
            arc = math.sin(math.pi * u) * arc_amp
            ou_x = ou_x * 0.82 + self._rng.uniform(-1.5, 1.5)
            ou_y = ou_y * 0.82 + self._rng.uniform(-1.5, 1.5)
            cx = int(round(hx1 + dx * s + nx * arc + ou_x))
            cy = int(round(hy1 + dy * s + ny * arc + ou_y))
            env = _pad_envelope(u)
            frames.append(
                TouchFrame(
                    dt_ms=0 if i == 0 else self.frame_dt_ms,
                    contacts=[
                        TouchContact(
                            contact_id=contact_id,
                            x=cx,
                            y=cy,
                            tip=True,
                            in_range=True,
                            pressure=max(20, int(round(peak_p * env))),
                            width=max(20, int(round(peak_w * env))),
                            height=max(22, int(round(peak_h * env))),
                        )
                    ],
                )
            )
        last_c = frames[-1].contacts[0]
        frames.append(
            TouchFrame(
                dt_ms=self.frame_dt_ms,
                contacts=[
                    TouchContact(
                        contact_id=contact_id,
                        x=last_c.x,
                        y=last_c.y,
                        tip=False,
                        in_range=False,
                        pressure=0,
                        width=0,
                        height=0,
                    )
                ],
            )
        )
        return frames

    def build_pinch(
        self,
        cx_hid: int,
        cy_hid: int,
        *,
        direction: Literal["pinch_out", "pinch_in"] = "pinch_out",
        span_scale: float = 1.0,
        duration_ms: int | None = None,
    ) -> list[TouchFrame]:
        """Build a 2-finger pinch_out (zoom in) or pinch_in (zoom out) frame sequence."""
        if self.corpus is not None:
            warped = self.corpus.warp_pinch(
                cx_hid,
                cy_hid,
                direction=direction,
                span_scale=span_scale,
                duration_ms=duration_ms,
                hid_span_x=self.hid_span_x,
                hid_span_y=self.hid_span_y,
                frame_dt_ms=self.frame_dt_ms,
            )
            if warped is not None:
                return warped

        # Mathematical 2-finger fallback when no pinch corpus is present
        dur = max(180, min(900, int(duration_ms or 360)))
        steps = max(18, dur // self.frame_dt_ms)
        r_start = (80.0 if direction == "pinch_out" else 280.0) * span_scale
        r_end = (280.0 if direction == "pinch_out" else 80.0) * span_scale
        ang = self._rng.uniform(0.55, 1.05)  # natural diagonal 2-finger angle
        cos_a, sin_a = math.cos(ang), math.sin(ang)
        sx = self.hid_span_x / 1080.0
        sy = self.hid_span_y / 2400.0
        peak_p, peak_w, peak_h = self._base_pad()

        frames: list[TouchFrame] = []
        for i in range(steps):
            u = i / max(1, steps - 1)
            r = r_start + (r_end - r_start) * _min_jerk(u)
            env = _pad_envelope(u)
            dx_h = r * cos_a * sx
            dy_h = r * sin_a * sy
            c0 = TouchContact(
                contact_id=0,
                x=int(round(cx_hid - dx_h)),
                y=int(round(cy_hid - dy_h)),
                tip=True,
                in_range=True,
                pressure=max(18, int(round(peak_p * env))),
                width=max(20, int(round(peak_w * env))),
                height=max(22, int(round(peak_h * env))),
            )
            c1 = TouchContact(
                contact_id=1,
                x=int(round(cx_hid + dx_h)),
                y=int(round(cy_hid + dy_h)),
                tip=True,
                in_range=True,
                pressure=max(18, int(round(peak_p * env))),
                width=max(20, int(round(peak_w * env))),
                height=max(22, int(round(peak_h * env))),
            )
            frames.append(TouchFrame(dt_ms=0 if i == 0 else self.frame_dt_ms, contacts=[c0, c1]))
        l0, l1 = frames[-1].contacts
        frames.append(
            TouchFrame(
                dt_ms=self.frame_dt_ms,
                contacts=[
                    TouchContact(contact_id=0, x=l0.x, y=l0.y, tip=False, in_range=False, pressure=0, width=0, height=0),
                    TouchContact(contact_id=1, x=l1.x, y=l1.y, tip=False, in_range=False, pressure=0, width=0, height=0),
                ],
            )
        )
        return frames

    # --- Stateful Streaming Touch Builders (touch_down / touch_move / touch_up) ---

    def build_touch_down(self, hx: int, hy: int, *, contact_id: int = 0) -> list[TouchFrame]:
        """Soft 50ms finger landing ramp ending in pressed HOLD state (no tip=0)."""
        peak_p, peak_w, peak_h = self._base_pad()
        steps = 10
        frames: list[TouchFrame] = []
        for i in range(steps):
            u = i / (steps - 1)
            env = 0.35 + 0.65 * math.sin(u * math.pi * 0.5)
            frames.append(
                TouchFrame(
                    dt_ms=0 if i == 0 else self.frame_dt_ms,
                    contacts=[
                        TouchContact(
                            contact_id=contact_id,
                            x=hx,
                            y=hy,
                            tip=True,
                            in_range=True,
                            pressure=max(20, int(round(peak_p * env))),
                            width=max(22, int(round(peak_w * env))),
                            height=max(24, int(round(peak_h * env))),
                        )
                    ],
                )
            )
        return frames

    def build_touch_move_path(
        self,
        start_hid: tuple[int, int],
        waypoints_hid: Sequence[tuple[int, int]],
        *,
        ms_per_segment: int = 120,
        contact_id: int = 0,
    ) -> list[TouchFrame]:
        """Smoothly glide an already-held finger across 1 or more waypoints (stays pressed)."""
        if not waypoints_hid:
            raise ValueError("waypoints_hid must be non-empty")
        peak_p, peak_w, peak_h = self._base_pad()
        frames: list[TouchFrame] = []
        cur_x, cur_y = start_hid
        steps_per_seg = max(6, int(ms_per_segment) // self.frame_dt_ms)

        for seg_idx, (tx, ty) in enumerate(waypoints_hid):
            dx = float(tx - cur_x)
            dy = float(ty - cur_y)
            for i in range(1, steps_per_seg + 1):
                u = i / steps_per_seg
                # Multi-segment turns keep momentum instead of hard-stopping at interior vertices
                s = _min_jerk(u) if len(waypoints_hid) == 1 else (0.5 - 0.5 * math.cos(math.pi * u))
                cx = int(round(cur_x + dx * s + self._rng.uniform(-1.0, 1.0)))
                cy = int(round(cur_y + dy * s + self._rng.uniform(-1.0, 1.0)))
                frames.append(
                    TouchFrame(
                        dt_ms=0 if (seg_idx == 0 and i == 1) else self.frame_dt_ms,
                        contacts=[
                            TouchContact(
                                contact_id=contact_id,
                                x=cx,
                                y=cy,
                                tip=True,
                                in_range=True,
                                pressure=peak_p + int(self._rng.uniform(-4, 4)),
                                width=peak_w,
                                height=peak_h,
                            )
                        ],
                    )
                )
            cur_x, cur_y = tx, ty
        return frames

    def build_touch_up(self, hx: int, hy: int, *, contact_id: int = 0) -> list[TouchFrame]:
        """Soft 25ms finger-pad contraction ramp ending in tip=0."""
        peak_p, peak_w, peak_h = self._base_pad()
        frames: list[TouchFrame] = []
        for idx, scale in enumerate((0.72, 0.42, 0.18)):
            frames.append(
                TouchFrame(
                    dt_ms=0 if idx == 0 else self.frame_dt_ms,
                    contacts=[
                        TouchContact(
                            contact_id=contact_id,
                            x=hx,
                            y=hy,
                            tip=True,
                            in_range=True,
                            pressure=max(12, int(round(peak_p * scale))),
                            width=max(14, int(round(peak_w * scale))),
                            height=max(16, int(round(peak_h * scale))),
                        )
                    ],
                )
            )
        frames.append(
            TouchFrame(
                dt_ms=self.frame_dt_ms,
                contacts=[
                    TouchContact(
                        contact_id=contact_id,
                        x=hx,
                        y=hy,
                        tip=False,
                        in_range=False,
                        pressure=0,
                        width=0,
                        height=0,
                    )
                ],
            )
        )
        return frames

    # --- Humanized BLE Keyboard Event Sequence Builders ---

    def build_single_key(self, key_name: str) -> list[KeyEvent]:
        k = key_name.strip().lower()
        dwell = int(self._rng.uniform(62, 118))
        if k in SYSCTRL_CODES:
            code = SYSCTRL_CODES[k]
            return [
                KeyEvent(dt_ms=0, kind=KeyKind.SYSCTRL, report=bytes([code])),
                KeyEvent(dt_ms=dwell, kind=KeyKind.SYSCTRL, report=b"\x00"),
            ]
        if k in CONSUMER_CODES:
            code = CONSUMER_CODES[k]
            rep_down = bytes([code & 0xFF, (code >> 8) & 0xFF])
            return [
                KeyEvent(dt_ms=0, kind=KeyKind.CONSUMER, report=rep_down),
                KeyEvent(dt_ms=dwell, kind=KeyKind.CONSUMER, report=b"\x00\x00"),
            ]
        if k not in HID_KEY_CODES:
            raise ValueError(f"Unsupported key name: {key_name!r}")
        kc = HID_KEY_CODES[k]
        return [
            KeyEvent(dt_ms=0, kind=KeyKind.KEYBOARD, report=bytes([0, 0, kc, 0, 0, 0, 0, 0])),
            KeyEvent(dt_ms=dwell, kind=KeyKind.KEYBOARD, report=b"\x00" * 8),
        ]

    def build_combo_key(self, modifier_mask: int, key_name: str) -> list[KeyEvent]:
        """Natural 4-step two-finger asynchronous sequence: Mod down -> Key down -> Key up -> Mod up."""
        k = key_name.strip().lower()
        if k not in HID_KEY_CODES:
            raise ValueError(f"Unsupported combo key: {key_name!r}")
        kc = HID_KEY_CODES[k]
        t_lead = int(self._rng.uniform(42, 68))
        t_hold = int(self._rng.uniform(72, 108))
        t_tail = int(self._rng.uniform(32, 58))
        return [
            KeyEvent(dt_ms=0, kind=KeyKind.KEYBOARD, report=bytes([modifier_mask, 0, 0, 0, 0, 0, 0, 0])),
            KeyEvent(dt_ms=t_lead, kind=KeyKind.KEYBOARD, report=bytes([modifier_mask, 0, kc, 0, 0, 0, 0, 0])),
            KeyEvent(dt_ms=t_hold, kind=KeyKind.KEYBOARD, report=bytes([modifier_mask, 0, 0, 0, 0, 0, 0, 0])),
            KeyEvent(dt_ms=t_tail, kind=KeyKind.KEYBOARD, report=b"\x00" * 8),
        ]

    def build_paste(self) -> list[KeyEvent]:
        return self.build_combo_key(HID_MOD_LCTRL, "v")

    def build_select_all_and_delete(self) -> list[KeyEvent]:
        seq = self.build_combo_key(HID_MOD_LCTRL, "a")
        gap = int(self._rng.uniform(85, 135))
        del_seq = self.build_single_key("backspace")
        del_seq[0].dt_ms = gap
        return seq + del_seq
