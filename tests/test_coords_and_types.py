"""Tests for coordinate system contract, A3/Locator validation, and secret-safe config."""
from __future__ import annotations

import math
from pathlib import Path
import pytest

from toco.config import TocoSettings
from toco.core.coords import norm_box_to_pixel, norm_to_pixel, pixel_box_to_norm, pixel_to_norm
from toco.core.types import A3Spec, Locator, TocoValidationError


def test_norm_pixel_roundtrip_and_boundaries():
    size = (1080, 2400)
    assert norm_to_pixel(0, 0, size) == (0, 0)
    assert norm_to_pixel(1000, 1000, size) == (1079, 2399)
    cx, cy = norm_to_pixel(500, 500, size)
    assert 539 <= cx <= 540 and 1199 <= cy <= 1200

    nx, ny = pixel_to_norm(cx, cy, size)
    assert abs(nx - 500.0) <= 1.0 and abs(ny - 500.0) <= 1.0


def test_norm_rejects_out_of_bounds_without_silent_clamping():
    size = (1080, 2400)
    for bad in [(-0.1, 500), (500, 1000.1), (math.nan, 100), (100, math.inf)]:
        with pytest.raises(TocoValidationError):
            norm_to_pixel(bad[0], bad[1], size)

    with pytest.raises(TocoValidationError):
        pixel_to_norm(1080, 100, size)

    with pytest.raises(TocoValidationError):
        norm_box_to_pixel([500, 500, 400, 600], size)


def test_box_conversion_roundtrip():
    size = (1080, 2400)
    px = norm_box_to_pixel([100, 200, 600, 800], size)
    assert px == [108, 480, 648, 1920]
    back = pixel_box_to_norm(px, size)
    assert back == [100.0, 200.0, 600.0, 800.0]


def test_a3_spec_and_locator_validation():
    a3 = A3Spec(
        visual_appearance="白色圆形开关滑块",
        relative_anchor="「HDR 亮度增强」这一行最右侧",
        click_target_hint="开关滑块本体",
    )
    inst = a3.to_instruction()
    assert "HDR 亮度增强" in inst
    assert "白色圆形开关滑块" in inst
    assert "开关滑块本体" in inst

    loc = Locator(kind="vision", a3=a3)
    assert loc.resolved_instruction() == inst

    with pytest.raises(ValueError):
        Locator(kind="vision")

    with pytest.raises(ValueError):
        Locator(kind="coord", x=1050, y=200)

    loc_coord = Locator(kind="coord", x=250, y=750)
    assert loc_coord.x == 250 and loc_coord.y == 750


def test_config_never_leaks_secrets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("GEMINI_API_KEY", "SUPER_SECRET_GEMINI_KEY_12345")
    monkeypatch.setenv("TOCO_BRIDGE_TOKEN", "SUPER_SECRET_BRIDGE_TOKEN_98765")
    settings = TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    pub = settings.to_public_dict()
    serialized = str(pub)
    assert "SUPER_SECRET_GEMINI_KEY_12345" not in serialized
    assert "SUPER_SECRET_BRIDGE_TOKEN_98765" not in serialized
    assert pub["gemini_api_key_source"] == "env:GEMINI_API_KEY"
    assert pub["bridge_token_source"] == "env:TOCO_BRIDGE_TOKEN"
