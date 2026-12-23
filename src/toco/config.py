"""Configuration and secure credential resolution for Toco.

Secrets are kept in process memory only and never emitted to logs, DB, or reports.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Literal


def _detect_repo_root() -> Path:
    env_root = os.environ.get("TOCO_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    # src/toco/config.py -> repo root is 3 levels up
    return Path(__file__).resolve().parents[2]


def _read_dotenv_value(path: Path, key: str) -> str | None:
    if not path.is_file():
        return None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            val = v.strip().strip('"').strip("'")
            if val:
                return val
    return None


@dataclass(slots=True)
class TocoSettings:
    """Runtime settings for Toco v5.3."""

    repo_root: Path = field(default_factory=_detect_repo_root)
    data_dir: Path | None = None
    knowledge_base_dir: Path | None = None

    driver: Literal["adb", "hardware"] = "adb"
    adb_serial: str | None = None
    adb_model: str = "Pixel_8a"
    esp32_port: str | None = None
    uvc_device_index: int | None = None
    hardware_calib_file: Path | None = None
    allow_ble_keyboard: bool = False

    bridge_endpoint: str = "http://192.168.1.100:8765"
    bridge_token_file: Path | None = None

    decision_model: str = "gemini-decision-2"
    gemini_max_rpm: int = 120

    ocr_backend: Literal["vision", "hybrid", "rapidocr"] = "vision"
    ocr_idle_timeout_s: int = 60
    ocr_upscale_threshold_px: int = 720

    mcp_inline_image: bool = True
    mcp_image_max_edge: int = 1600
    mcp_image_format: Literal["webp", "jpeg", "png"] = "png"
    mcp_jpeg_quality: int = 92
    mcp_image_max_bytes: int = 0

    max_session_steps: int = 80
    max_session_cost_usd: float = 1.0
    loop_repeat_threshold: int = 3
    recent_frame_ttl_ms: int = 1500

    allow_sibling_dev_fallbacks: bool = True

    def __post_init__(self) -> None:
        self.repo_root = Path(self.repo_root).expanduser().resolve()
        env_ttl = os.environ.get("TOCO_RECENT_FRAME_TTL_MS", "").strip()
        if env_ttl.isdigit():
            self.recent_frame_ttl_ms = int(env_ttl)
        self.recent_frame_ttl_ms = max(0, int(self.recent_frame_ttl_ms))
        if self.data_dir is None:
            env_data = os.environ.get("TOCO_DATA_DIR", "").strip()
            self.data_dir = Path(env_data).expanduser().resolve() if env_data else (self.repo_root / "data")
        else:
            self.data_dir = Path(self.data_dir).expanduser().resolve()

        if self.knowledge_base_dir is None:
            self.knowledge_base_dir = self.repo_root / "knowledge_base"
        else:
            self.knowledge_base_dir = Path(self.knowledge_base_dir).expanduser().resolve()

        env_drv = os.environ.get("TOCO_DRIVER", "").strip().lower()
        if env_drv in ("adb", "hardware"):
            self.driver = env_drv  # type: ignore[assignment]
        if self.adb_serial is None:
            self.adb_serial = os.environ.get("TOCO_ADB_SERIAL", "").strip() or None
        self.adb_model = os.environ.get("TOCO_ADB_MODEL", self.adb_model).strip() or self.adb_model
        if self.esp32_port is None:
            self.esp32_port = os.environ.get("TOCO_ESP32_PORT", "").strip() or None
        if self.uvc_device_index is None:
            env_uvc = os.environ.get("TOCO_UVC_DEVICE_INDEX", "").strip()
            if env_uvc.isdigit():
                self.uvc_device_index = int(env_uvc)
        if self.hardware_calib_file is None:
            env_cal = os.environ.get("TOCO_HARDWARE_CALIB_FILE", "").strip()
            self.hardware_calib_file = Path(env_cal).expanduser().resolve() if env_cal else None
        env_ble = os.environ.get("TOCO_ALLOW_BLE_KEYBOARD", "").strip().lower()
        if env_ble in ("1", "true", "yes", "on"):
            self.allow_ble_keyboard = True
        self.bridge_endpoint = (
            os.environ.get("TOCO_BRIDGE_ENDPOINT", self.bridge_endpoint).strip().rstrip("/")
            or self.bridge_endpoint
        )
        if self.bridge_token_file is None:
            tf = os.environ.get("TOCO_BRIDGE_TOKEN_FILE", "").strip()
            self.bridge_token_file = Path(tf).expanduser().resolve() if tf else None

        env_rpm = os.environ.get("TOCO_GEMINI_MAX_RPM", "").strip()
        if env_rpm.isdigit():
            self.gemini_max_rpm = max(1, int(env_rpm))

        env_model = os.environ.get("TOCO_DECISION_MODEL", "").strip()
        if env_model:
            self.decision_model = env_model

        env_max_steps = os.environ.get("TOCO_MAX_SESSION_STEPS", "").strip()
        if env_max_steps.isdigit():
            self.max_session_steps = int(env_max_steps)

        env_max_cost = os.environ.get("TOCO_MAX_SESSION_COST_USD", "").strip()
        if env_max_cost:
            try:
                self.max_session_cost_usd = max(0.0, float(env_max_cost))
            except ValueError:
                pass

        env_inline = os.environ.get("TOCO_MCP_INLINE_IMAGE", "").strip().lower()
        if env_inline in ("0", "false", "no", "off"):
            self.mcp_inline_image = False
        elif env_inline in ("1", "true", "yes", "on"):
            self.mcp_inline_image = True

        env_img_fmt = os.environ.get("TOCO_MCP_IMAGE_FORMAT", "").strip().lower()
        if env_img_fmt in ("webp", "jpeg", "png"):
            self.mcp_image_format = env_img_fmt  # type: ignore[assignment]

        env_img_edge = os.environ.get("TOCO_MCP_IMAGE_MAX_EDGE", "").strip()
        if env_img_edge.isdigit():
            self.mcp_image_max_edge = max(0, int(env_img_edge))

        env_img_bytes = os.environ.get("TOCO_MCP_IMAGE_MAX_BYTES", "").strip()
        if env_img_bytes.isdigit():
            self.mcp_image_max_bytes = max(0, int(env_img_bytes))

        env_ocr = os.environ.get("TOCO_OCR_BACKEND", "").strip().lower()
        if env_ocr in ("vision", "hybrid", "rapidocr"):
            self.ocr_backend = env_ocr  # type: ignore[assignment]

        env_ocr_idle = os.environ.get("TOCO_OCR_IDLE_TIMEOUT_S", "").strip()
        if env_ocr_idle.isdigit():
            self.ocr_idle_timeout_s = max(1, int(env_ocr_idle))

        env_ocr_up = os.environ.get("TOCO_OCR_UPSCALE_THRESHOLD", "").strip()
        if env_ocr_up.isdigit():
            self.ocr_upscale_threshold_px = max(0, int(env_ocr_up))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "toco.db"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "device.lock"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def resolve_gemini_api_key(self) -> tuple[str | None, str]:
        """Resolve GEMINI_API_KEY without ever exposing the secret value in source labels."""
        env_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if env_key:
            return env_key, "env:GEMINI_API_KEY"

        local_env = self.repo_root / ".env.local"
        local_key = _read_dotenv_value(local_env, "GEMINI_API_KEY")
        if local_key:
            return local_key, f"file:{self.repo_root.name}/.env.local"

        if self.allow_sibling_dev_fallbacks:
            sibling = self.repo_root.parent / "benchmark" / "v3" / ".env.local"
            sib_key = _read_dotenv_value(sibling, "GEMINI_API_KEY")
            if sib_key:
                return sib_key, "file:../benchmark/v3/.env.local"

        return None, "missing"

    def resolve_gemini_fallback_api_key(self) -> tuple[str | None, str]:
        """Resolve optional secondary Gemini API key for automatic 429 spillover via DecisionKeyPoolGateway."""
        for env_name in ("GEMINI_API_KEY_FALLBACK", "GEMINI_PAID_API_KEY"):
            val = os.environ.get(env_name, "").strip()
            if val:
                return val, f"env:{env_name}"
        local_env = self.repo_root / ".env.local"
        for key_name in ("GEMINI_API_KEY_FALLBACK", "GEMINI_PAID_API_KEY"):
            val = _read_dotenv_value(local_env, key_name)
            if val:
                return val, f"file:{self.repo_root.name}/.env.local:{key_name}"
        return None, "missing"

    def resolve_bridge_token(self) -> tuple[str | None, str]:
        """Resolve LAN clipboard bridge Bearer token."""
        env_tok = os.environ.get("TOCO_BRIDGE_TOKEN", "").strip()
        if env_tok:
            return env_tok, "env:TOCO_BRIDGE_TOKEN"

        local_env = self.repo_root / ".env.local"
        dotenv_tok = _read_dotenv_value(local_env, "TOCO_BRIDGE_TOKEN")
        if dotenv_tok:
            return dotenv_tok, f"file:{self.repo_root.name}/.env.local"

        candidates: list[tuple[Path, str]] = []
        if self.bridge_token_file is not None:
            candidates.append((self.bridge_token_file, "file:TOCO_BRIDGE_TOKEN_FILE"))
        candidates.append((self.repo_root / ".private" / "bridge_token", f"file:{self.repo_root.name}/.private/bridge_token"))
        if self.allow_sibling_dev_fallbacks:
            candidates.append(
                (
                    self.repo_root.parent / "experiments" / "clipboard_latency" / ".private" / "token",
                    "file:../experiments/clipboard_latency/.private/token",
                )
            )

        for path, label in candidates:
            if path.is_file():
                val = path.read_text(encoding="utf-8").strip()
                if val:
                    return val, label

        return None, "missing"

    def to_public_dict(self) -> dict[str, object]:
        """Return safe non-secret config summary for diagnostics & logs."""
        _, key_src = self.resolve_gemini_api_key()
        _, fb_src = self.resolve_gemini_fallback_api_key()
        _, tok_src = self.resolve_bridge_token()
        return {
            "repo_root": str(self.repo_root),
            "data_dir": str(self.data_dir),
            "driver": self.driver,
            "adb_serial": self.adb_serial,
            "adb_model": self.adb_model,
            "esp32_port": self.esp32_port,
            "uvc_device_index": self.uvc_device_index,
            "allow_ble_keyboard": self.allow_ble_keyboard,
            "bridge_endpoint": self.bridge_endpoint,
            "decision_model": self.decision_model,
            "gemini_max_rpm": self.gemini_max_rpm,
            "gemini_api_key_source": key_src,
            "gemini_fallback_api_key_source": fb_src,
            "bridge_token_source": tok_src,
            "max_session_steps": self.max_session_steps,
            "max_session_cost_usd": self.max_session_cost_usd,
            "mcp_inline_image": self.mcp_inline_image,
            "mcp_image_format": self.mcp_image_format,
            "mcp_image_max_edge": self.mcp_image_max_edge,
            "mcp_image_max_bytes": self.mcp_image_max_bytes,
            "ocr_backend": self.ocr_backend,
            "ocr_idle_timeout_s": self.ocr_idle_timeout_s,
            "ocr_upscale_threshold_px": self.ocr_upscale_threshold_px,
        }
