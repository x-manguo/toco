"""Tests for resolution-adaptive internal vision tools and unified [0..1000] MCP boundary."""
from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path

from mcp import types as mcp_types
from PIL import Image, ImageDraw

from tests.test_tools_e2e import AlwaysCenterDecisionClient, FakeDeviceDriver
from toco.config import TocoSettings
from toco.hosts.mcp_server import build_mcp_server
from toco.runtime.controller import TocoRuntime
from toco.tools.actions import _compute_screen_change
from toco.tools.judge import draw_crosshair_marker, verify_marked_target
from toco.tools.locate import (
    adaptive_micro_crop_size,
    adaptive_wide_strip_height,
    compute_micro_box,
    compute_wide_strip_box,
    draw_grid,
    render_crosshair_preview,
    render_wide_strip_with_roi,
)
from toco.tools.stream_touch import _draw_steer_hud, compute_directional_target_px


def test_locate_adaptive_dimensions_preserve_fov_across_resolutions():
    assert adaptive_micro_crop_size((1080, 2400)) == 350
    assert adaptive_wide_strip_height((1080, 2400)) == 640

    # Hardware UVC capture frame (486x1080) preserves exact ~32.5% width / ~26.7% height FOV
    assert adaptive_micro_crop_size((486, 1080)) == 158
    assert adaptive_wide_strip_height((486, 1080)) == 288

    # High-DPI flagship & landscape frames scale smoothly without exceeding bounds
    assert adaptive_micro_crop_size((1440, 3120)) == 467
    assert adaptive_micro_crop_size((1080, 486)) == 158

    mbox = compute_micro_box((486, 1080), [243, 540])
    assert (mbox[2] - mbox[0], mbox[3] - mbox[1]) == (158, 158)
    sbox = compute_wide_strip_box((486, 1080), mbox)
    assert sbox[2] - sbox[0] == 486 and sbox[3] - sbox[1] == 288

    img = Image.new("RGB", (486, 1080), (240, 240, 245))
    strip_img, got_sbox = render_wide_strip_with_roi(img, mbox)
    assert strip_img.size == (486, 288) and got_sbox == sbox

    grid_img, cells, meta = draw_grid(img, 5, 11)
    assert len(cells) == 55 and meta["source_size"] == [486, 1080]
    assert grid_img.size[0] > 486 and grid_img.size[1] > 1080

    preview = render_crosshair_preview(img, [243, 540])
    assert max(preview.size) >= 360


def test_hollow_crosshair_preserves_inner_glyph_and_verifies_on_highres_crop():
    # White canvas with a distinctive blue pixel inside the hollow window around target (243, 540)
    img = Image.new("RGB", (486, 1080), (255, 255, 255))
    img.putpixel((243 + 4, 540), (10, 80, 220))
    marked = draw_crosshair_marker(img, (243, 540))
    # Hollow window keeps inner pixel intact instead of obscuring tiny icons like `0` or `⋮`
    assert marked.getpixel((243 + 4, 540)) == (10, 80, 220)

    captured_payloads: list[dict] = []

    class CapturingDecisionClient:
        def create_decision(self, payload: dict) -> dict:
            captured_payloads.append(payload)
            return {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 15.0,
                "response": {
                    "usage": {"total_input_tokens": 500},
                    "answers": {"answer": {"noul": 0.92, "confidence": 0.92}},
                },
            }

        def health_probe(self) -> dict:
            return {"api_ok": True}

    out = verify_marked_target(
        CapturingDecisionClient(),
        img,
        (243, 540),
        "三点更多菜单图标",
        threshold=0.65,
    )
    assert out["verified"] is True
    assert len(captured_payloads) == 1
    # Verify Figure 2 was upscaled cleanly to >= 840px before painting the crisp crosshair
    import base64
    import io

    img_blocks = [b for b in captured_payloads[0]["input"] if b.get("type") == "image"]
    assert len(img_blocks) == 2
    fig2 = Image.open(io.BytesIO(base64.b64decode(img_blocks[1]["data"])))
    assert max(fig2.size) >= 840


def test_compute_directional_target_is_isotropic_on_non_square_screens():
    # On 486x1080 (9:20), distance_norm=100 must travel ~48.6px in right, down, AND diagonal!
    cx, cy = 240, 540
    rx, ry = compute_directional_target_px(cx, cy, (486, 1080), direction="right", distance_norm=100)
    dx, dy = compute_directional_target_px(cx, cy, (486, 1080), direction="down", distance_norm=100)
    drx, dry = compute_directional_target_px(cx, cy, (486, 1080), direction="down_right", distance_norm=100)

    d_right = math.hypot(rx - cx, ry - cy)
    d_down = math.hypot(dx - cx, dy - cy)
    d_diag = math.hypot(drx - cx, dry - cy)
    assert abs(d_right - 49.0) <= 1.0
    assert abs(d_down - 49.0) <= 1.0
    assert abs(d_diag - 49.0) <= 1.5

    hud = _draw_steer_hud(Image.new("RGB", (486, 1080), (30, 30, 30)), cur_px=(240, 540), trail_px=[(200, 500), (240, 540)], target_px=(300, 600))
    assert hud.size == (486, 1080)


def test_compute_screen_change_detects_small_digit_updates_and_ignores_hdmi_noise():
    # 1. Tiny local digit change on pure white 486x1080 screen (like BrowserMultiply 6 -> 5)
    before = Image.new("RGB", (486, 1080), (255, 255, 255))
    after = before.copy()
    d = ImageDraw.Draw(after)
    d.rectangle((220, 480, 242, 512), fill=(20, 20, 20))
    delta = _compute_screen_change(before, after)
    assert delta["screen_changed"] is True
    assert delta["max_tile_changed_ratio"] > 0.03

    # 2. Mild uniform HDMI capture noise (+/- 4 RGB) should NOT trigger false screen_changed
    noisy = Image.new("RGB", (486, 1080), (251, 252, 251))
    delta_noise = _compute_screen_change(before, noisy)
    assert delta_noise["screen_changed"] is False

    # 3. Landscape screen works cleanly without distortion errors
    land_a = Image.new("RGB", (1080, 486), (20, 20, 20))
    land_b = land_a.copy()
    ImageDraw.Draw(land_b).rectangle((500, 200, 540, 240), fill=(240, 240, 240))
    assert _compute_screen_change(land_a, land_b)["screen_changed"] is True


def test_mcp_boundary_hides_raw_pixels_from_llm_but_preserves_inspect_run(tmp_path: Path):
    class HardwareResDriver(FakeDeviceDriver):
        def screenshot(self) -> Image.Image:
            return super().screenshot().resize((486, 1080))

    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=HardwareResDriver(),
        decision_client=AlwaysCenterDecisionClient(),
        session_title="norm_mcp_boundary",
    )
    server = build_mcp_server(rt)

    async def _run() -> None:
        tools = {t.name: t for t in await server.list_tools()}
        tm_props = tools["touch_move"].input_schema.get("properties", {})
        assert "distance_norm" in tm_props and "distance_px" not in tm_props
        mu_props = tools["move_until"].input_schema.get("properties", {})
        assert "step_sizes_norm" in mu_props and "step_sizes_px" not in mu_props

        # observe: exposes orientation + coord_space, strips raw 486x1080 dimensions
        obs_res = await server.call_tool("observe", {})
        obs_text = next(b for b in obs_res.content if isinstance(b, mcp_types.TextContent)).text
        obs_env = json.loads(obs_text)
        assert obs_env["data"]["orientation"] == "portrait"
        assert obs_env["data"]["coord_space"] == "0..1000"
        assert "width" not in obs_env["data"] and "height" not in obs_env["data"]
        assert "486x1080" not in obs_env["summary"]

        # tap: exposes point_norm, strips point_px & screen_size
        tap_res = await server.call_tool("tap", {"x": 500, "y": 500, "wait_after_s": 0.0})
        tap_text = next(b for b in tap_res.content if isinstance(b, mcp_types.TextContent)).text
        tap_env = json.loads(tap_text)
        assert tap_env["data"]["point_norm"] == [500.0, 500.0]
        assert "point_px" not in tap_env["data"]
        assert "screen_size" not in tap_env["data"]
        assert "px=" not in tap_env["summary"]

        # inspect_run detail retains full pixel forensics for developers
        ins_res = await server.call_tool("inspect_run", {"run_id": tap_env["run_id"], "mode": "detail"})
        ins_env = json.loads(ins_res.content[0].text)
        assert ins_env["data"]["output"]["screen_size"] == [486, 1080]
        assert "point_px" in ins_env["data"]["output"]

    try:
        asyncio.run(_run())
    finally:
        rt.close()


def test_encode_for_mcp_adaptive_byte_budget_stays_under_10kb(tmp_path: Path):
    import base64
    from toco.storage.media import MediaStore

    store = MediaStore(tmp_path / "media")
    # Build a high-entropy colorful synthetic screenshot (like an app drawer) that exceeds 40KB at q85
    img = Image.new("RGB", (486, 1080), (18, 22, 30))
    d = ImageDraw.Draw(img)
    for row in range(7):
        for col in range(4):
            x0, y0 = 24 + col * 114, 90 + row * 135
            d.rounded_rectangle((x0, y0, x0 + 82, y0 + 82), radius=18, fill=((row * 47) % 255, (col * 73 + 60) % 255, 190))
            d.text((x0 + 8, y0 + 92), f"App_{row}_{col}", fill=(240, 240, 240))
    mid, _, _ = store.save_image(img, tag="busy_drawer")

    for fmt in ("webp", "jpeg"):
        b64, mime = store.encode_for_mcp(mid, max_edge=1080, fmt=fmt, jpeg_quality=85, max_bytes=9600)
        raw = base64.b64decode(b64)
        assert len(raw) <= 9600, f"{fmt} exceeded budget: {len(raw)}"
        assert mime in ("image/webp", "image/jpeg")
