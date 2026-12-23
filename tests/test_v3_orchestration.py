"""Unit tests for v5.3 lossless stitching & shared test stubs (`_FakeDriver`, `_StubDecisionClient`)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from tests.test_tools_e2e import FakeDeviceDriver
from toco.core.types import DeviceIdentity
from toco.tools.stitch import compute_scroll_deltas, stitch_screenshots


def _make_textured_canvas(w: int = 360, h: int = 1800) -> Image.Image:
    """Create a rich synthetic vertical canvas with distinct horizontal color/stripe patterns."""
    img = Image.new("RGB", (w, h), (250, 250, 250))
    draw = ImageDraw.Draw(img)
    rng = np.random.default_rng(42)
    for y in range(0, h, 36):
        c1 = tuple(int(v) for v in rng.integers(30, 220, size=3))
        c2 = tuple(int(v) for v in rng.integers(30, 220, size=3))
        draw.rectangle([20, y + 4, w // 2 - 10, y + 26], fill=c1)
        draw.rectangle([w // 2 + 10, y + 8, w - 20, y + 30], fill=c2)
    return img


def _make_scrolled_frames(
    tmp_path: Path,
    *,
    top_h: int = 80,
    bot_h: int = 70,
    view_h: int = 450,
    step_y: int = 260,
    n_frames: int = 4,
    frame0_transparent_header: bool = True,
) -> list[Path]:
    w = 360
    full_h = top_h + bot_h + view_h + step_y * (n_frames + 1)
    canvas = _make_textured_canvas(w, full_h)
    paths: list[Path] = []
    for i in range(n_frames):
        frame = Image.new("RGB", (w, top_h + view_h + bot_h), (255, 255, 255))
        body = canvas.crop((0, i * step_y, w, i * step_y + view_h))
        frame.paste(body, (0, top_h))
        draw = ImageDraw.Draw(frame)
        if frame0_transparent_header and i == 0:
            draw.rectangle([0, 0, w, top_h], fill=(35, 95, 165))
        else:
            draw.rectangle([0, 0, w, top_h], fill=(240, 240, 245))
            draw.line([(0, top_h - 1), (w, top_h - 1)], fill=(180, 180, 185), width=2)
        draw.rectangle([0, top_h + view_h, w, top_h + view_h + bot_h], fill=(30, 30, 35))
        p = tmp_path / f"frame_{i}.png"
        frame.save(p)
        paths.append(p)
    return paths


class _StubDecisionClient:
    """Programmable Decision-2 mock client returning exact noul/choice answers."""

    def __init__(self, responder):
        self.responder = responder
        self.calls: list[dict[str, Any]] = []

    def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(payload)
        answers = self.responder(payload, len(self.calls))
        return {
            "api_ok": True,
            "http_status": 200,
            "latency_ms": 12.0,
            "response": {"answers": answers, "usage": {"total_input_tokens": 1000}},
        }

    def health_probe(self, *, model: str = "gemini-decision-2") -> dict[str, Any]:
        return {"ok": True, "api_ok": True, "model": model}


class _FakeDriver(FakeDeviceDriver):
    def __init__(self, frames: list[Image.Image]):
        super().__init__(change_screen_on_action=True)
        self.frames = frames

    def identity(self) -> DeviceIdentity:
        ident = super().identity()
        w, h = self.frames[0].size
        ident.screen_width = w
        ident.screen_height = h
        return ident

    def screenshot(self) -> Image.Image:
        return self.frames[min(self.frame_idx, len(self.frames) - 1)].copy()


def _noul(score: float) -> dict[str, Any]:
    return {"noul": score, "confidence": 0.99}


def _choice(pick: str, conf: float = 0.96) -> dict[str, Any]:
    return {"choice": pick, "confidence": conf, "probabilities": {pick: conf}}


def test_stitch_median_chrome_and_duplicate_skip(tmp_path: Path) -> None:
    frames = _make_scrolled_frames(tmp_path, top_h=80, bot_h=70, view_h=450, step_y=260, n_frames=4)
    dup_path = tmp_path / "frame_1_dup.png"
    Image.open(frames[1]).save(dup_path)
    seq = [frames[0], frames[1], dup_path, frames[2], frames[3]]

    out_png = tmp_path / "stitched.png"
    long_img, diag = stitch_screenshots(seq, out_png, chrome_mode="median")

    assert out_png.is_file()
    assert diag["valid_frames"] == 4
    assert diag["skipped_dups"] == [2]
    assert abs(diag["top_px"] - 80) <= 4
    assert abs(diag["bottom_px"] - 70) <= 4
    assert diag["zero_overlap_count"] == 0
    assert all(abs(ov - 190) <= 2 for ov in diag["overlaps"])
    assert abs(long_img.size[1] - 1380) <= 6


def test_compute_scroll_deltas_2frame_header_transition_fallback(tmp_path: Path) -> None:
    rng = np.random.default_rng(99)
    arr = np.full((1000, 300, 3), 255, dtype=np.uint8)
    arr[:90, :, :] = (245, 245, 245)
    for y in range(110, 950, 28):
        col = rng.integers(30, 210, size=(3,), dtype=np.uint8)
        arr[y : y + 16, 30:270, :] = col
    full = Image.fromarray(arr, mode="RGB")
    f0 = full.crop((0, 0, 300, 600)).copy()
    f1 = full.crop((0, 220, 300, 820)).copy()
    # Frame 0 dark transparent header -> Frame 1 opaque white sticky header (triggers top=0 fallback!)
    ImageDraw.Draw(f0).rectangle([0, 0, 300, 75], fill=(30, 30, 40))
    ImageDraw.Draw(f1).rectangle([0, 0, 300, 75], fill=(255, 255, 255))
    res = compute_scroll_deltas([f0, f1])
    assert res["overlaps"][0] > 180
    assert res["top_px"] > 0
    assert 190 <= res["cum_dy_px"][1] <= 250
