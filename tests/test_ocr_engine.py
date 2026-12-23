"""Tests for pluggable OCR engine (Scheme 1 Vision 2x Bicubic + Scheme 2 Hybrid/RapidOCR lazy worker)."""
from __future__ import annotations

import os
from pathlib import Path
import time
from typing import Any

import pytest

from toco.config import TocoSettings
from toco.tools import ocr_engine
from toco.tools.extract_items import ocr_text
from toco.tools.ocr_engine import (
    HybridOcrBackend,
    RapidOcrSubprocessBackend,
    VisionOcrBackend,
    get_default_ocr_backend_name,
    get_ocr_status,
    is_rapidocr_installed,
    list_ocr_backends,
    register_ocr_backend,
    run_ocr,
    set_default_ocr_backend,
)

MEDIA_DIR = Path(__file__).resolve().parents[1] / "data" / "media"


class _SpyBackend:
    def __init__(self, name: str, tag: str) -> None:
        self.name = name
        self.tag = tag
        self.calls: list[tuple[list[str], str]] = []
        self.shutdown_count = 0

    def run(
        self,
        image_paths: list[str | Path],
        *,
        purpose: str = "extract",
        bin_dir: str | Path | None = None,
    ) -> tuple[list[dict[str, Any]], float]:
        del bin_dir
        str_paths = [str(p) for p in image_paths]
        self.calls.append((str_paths, purpose))
        pages = [
            {
                "path": p,
                "width": 486,
                "height": 1080,
                "blocks": [{"text": f"{self.tag}:{purpose}", "x0": 0.1, "y0": 0.2, "x1": 0.5, "y1": 0.25, "conf": 0.99}],
            }
            for p in str_paths
        ]
        return pages, 1.5

    def status(self) -> dict[str, Any]:
        return {"backend": self.name, "tag": self.tag}

    def shutdown(self) -> None:
        self.shutdown_count += 1


def test_default_backend_is_vision_and_env_switching(monkeypatch: pytest.MonkeyPatch) -> None:
    set_default_ocr_backend(None)
    monkeypatch.delenv("TOCO_OCR_BACKEND", raising=False)
    assert get_default_ocr_backend_name() == "vision"
    assert set(list_ocr_backends()) >= {"vision", "hybrid", "rapidocr"}

    monkeypatch.setenv("TOCO_OCR_BACKEND", "hybrid")
    assert get_default_ocr_backend_name() == "hybrid"

    monkeypatch.setenv("TOCO_OCR_BACKEND", "rapidocr")
    assert get_default_ocr_backend_name() == "rapidocr"

    # Unknown value safely falls back to default "vision"
    monkeypatch.setenv("TOCO_OCR_BACKEND", "nonexistent_ocr_xyz")
    assert get_default_ocr_backend_name() == "vision"


def test_settings_ocr_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TOCO_OCR_BACKEND", raising=False)
    monkeypatch.delenv("TOCO_OCR_IDLE_TIMEOUT_S", raising=False)
    monkeypatch.delenv("TOCO_OCR_UPSCALE_THRESHOLD", raising=False)
    s0 = TocoSettings()
    assert s0.ocr_backend == "vision"
    assert s0.ocr_idle_timeout_s == 60
    assert s0.ocr_upscale_threshold_px == 720

    monkeypatch.setenv("TOCO_OCR_BACKEND", "hybrid")
    monkeypatch.setenv("TOCO_OCR_IDLE_TIMEOUT_S", "45")
    monkeypatch.setenv("TOCO_OCR_UPSCALE_THRESHOLD", "600")
    s1 = TocoSettings()
    pub = s1.to_public_dict()
    assert pub["ocr_backend"] == "hybrid"
    assert pub["ocr_idle_timeout_s"] == 45
    assert pub["ocr_upscale_threshold_px"] == 600


def test_pluggable_custom_backend_and_hybrid_purpose_routing() -> None:
    locate_spy = _SpyBackend("spy_locate", "FAST")
    extract_spy = _SpyBackend("spy_extract", "ACCURATE")
    hybrid = HybridOcrBackend(locate_backend=locate_spy, extract_backend=extract_spy)

    register_ocr_backend("test_hybrid_spy", hybrid)
    try:
        set_default_ocr_backend("test_hybrid_spy")
        pages_loc, _ = run_ocr(["/tmp/a.png"], purpose="locate")
        pages_ext, _ = run_ocr(["/tmp/b.png"], purpose="extract")

        assert len(locate_spy.calls) == 1
        assert locate_spy.calls[0] == (["/tmp/a.png"], "locate")
        assert pages_loc[0]["blocks"][0]["text"] == "FAST:locate"

        assert len(extract_spy.calls) == 1
        assert extract_spy.calls[0] == (["/tmp/b.png"], "extract")
        assert pages_ext[0]["blocks"][0]["text"] == "ACCURATE:extract"

        st = get_ocr_status("test_hybrid_spy")
        assert st["active_backend"] == "test_hybrid_spy"
        assert st["details"]["locate"]["tag"] == "FAST"
        assert st["details"]["extract"]["tag"] == "ACCURATE"
    finally:
        set_default_ocr_backend(None)
        hybrid.shutdown()
        assert locate_spy.shutdown_count == 1
        assert extract_spy.shutdown_count == 1


def test_rapidocr_graceful_fallback_when_uninstalled(monkeypatch: pytest.MonkeyPatch) -> None:
    fb = _SpyBackend("vision_fb", "FALLBACK")
    backend = RapidOcrSubprocessBackend(fallback_backend=fb)
    monkeypatch.setattr(ocr_engine, "is_rapidocr_installed", lambda: False)

    pages, _ = backend.run(["/tmp/frame.png"], purpose="extract")
    assert len(fb.calls) == 1
    assert pages[0]["blocks"][0]["text"] == "FALLBACK:extract"
    assert backend.is_worker_alive() is False


def test_ocr_text_uses_default_pluggable_backend_vision() -> None:
    battery_p = MEDIA_DIR / "after_key_a8b82a04fc0e3023.png"
    if not battery_p.is_file():
        pytest.skip("Real UVC media fixture not present")
    set_default_ocr_backend("vision")
    try:
        paras = ocr_text(battery_p)
        joined = "\n".join(paras)
        assert "80%" in joined
        assert "电池" in joined
    finally:
        set_default_ocr_backend(None)
