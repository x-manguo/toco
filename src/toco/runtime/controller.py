"""TocoRuntime: wires HAL, storage, Decision-1 gateway, budget/loop guards, and tools."""
from __future__ import annotations

import atexit
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from toco.config import TocoSettings
from toco.core.supervision import SubtaskSupervisor
from toco.core.types import ObservationSnapshot
from toco.devices.adb.driver import AdbDriver
from toco.devices.base import DeviceDriver, DeviceGate
from toco.devices.bridge import ClipboardBridgeClient
from toco.models.gateway import DecisionClient, GeminiDecisionsGateway
from toco.storage.db import RunStore
from toco.storage.html_report import export_session_html_report
from toco.storage.media import FrameCache, MediaStore
from toco.tools.actions import ActionTools
from toco.tools.hooks import NoopPreTapCheck, PreTapCheck
from toco.tools.locate import Decision1LocatorBackend, LocatorRegistry
from toco.tools.plan import PlanRunner
from toco.tools.readonly import ReadonlyTools
from toco.tools.recorder import RunRecorder
from toco.tools.text_input import TextInputRegistry


class TocoRuntime:
    """Top-level composition root shared by Shell A (MCP Server) and CLI."""

    def __init__(
        self,
        settings: TocoSettings | None = None,
        *,
        driver: DeviceDriver | None = None,
        decision_client: DecisionClient | None = None,
        pre_tap_check: PreTapCheck | None = None,
        session_title: str = "toco_session",
    ):
        self.settings = settings or TocoSettings()
        self.settings.ensure_dirs()

        self.store = RunStore(self.settings.db_path)
        self.media = MediaStore(self.settings.media_dir)
        self.frame_cache = FrameCache(ttl_ms=self.settings.recent_frame_ttl_ms)
        self.gate = DeviceGate(self.settings.lock_path)

        if driver is None:
            bridge_tok, _ = self.settings.resolve_bridge_token()
            if self.settings.driver == "hardware":
                from toco.devices.hardware.calibration import CalibrationProfile
                from toco.devices.hardware.driver import HardwareDriver

                profile = (
                    CalibrationProfile.load(self.settings.hardware_calib_file)
                    if self.settings.hardware_calib_file and self.settings.hardware_calib_file.is_file()
                    else CalibrationProfile.for_pixel8a_external()
                )
                self.driver: DeviceDriver = HardwareDriver(
                    esp32_port=self.settings.esp32_port,
                    uvc_device_index=self.settings.uvc_device_index,
                    profile=profile,
                    bridge_endpoint=self.settings.bridge_endpoint,
                    bridge_token=bridge_tok,
                    device_model=self.settings.adb_model,
                    allow_ble_keyboard=self.settings.allow_ble_keyboard,
                )
            else:
                bridge = ClipboardBridgeClient(self.settings.bridge_endpoint, token=bridge_tok)
                self.driver = AdbDriver(
                    serial=self.settings.adb_serial,
                    preferred_model=self.settings.adb_model,
                    bridge=bridge,
                )
        else:
            self.driver = driver
        atexit.register(self._safe_close_driver)

        if decision_client is None:
            api_key, key_src = self.settings.resolve_gemini_api_key()
            self.decision_client: DecisionClient = GeminiDecisionsGateway(
                api_key,
                key_source=key_src,
                max_rpm=self.settings.gemini_max_rpm,
            )
        else:
            self.decision_client = decision_client

        self.session_id, self.root_run_id = self.store.create_session(
            title=session_title,
            metadata=self.settings.to_public_dict(),
        )
        self.recorder = RunRecorder(self.store, self.session_id, self.root_run_id)
        self.supervisor = SubtaskSupervisor(media=self.media, store=self.store)

        self.locators = LocatorRegistry(
            Decision1LocatorBackend(self.decision_client, model=self.settings.decision_model)
        )
        self.text_inputs = TextInputRegistry()
        self._last_snapshot: ObservationSnapshot | None = None
        self._fingerprints: deque[tuple[str, str, str]] = deque(maxlen=12)

        self.actions = ActionTools(
            driver=self.driver,
            gate=self.gate,
            media=self.media,
            recorder=self.recorder,
            locators=self.locators,
            text_inputs=self.text_inputs,
            decision_client=self.decision_client,
            decision_model=self.settings.decision_model,
            pre_tap_check=pre_tap_check or NoopPreTapCheck(),
            on_snapshot=self._set_last_snapshot,
            on_action_fingerprint=self._check_loop_fingerprint,
            budget_check=self._check_budget,
            frame_cache=self.frame_cache,
        )
        self.readonly = ReadonlyTools(
            driver=self.driver,
            gate=self.gate,
            store=self.store,
            media=self.media,
            recorder=self.recorder,
            locators=self.locators,
            knowledge_base_dir=self.settings.knowledge_base_dir,
            get_last_snapshot=self._get_last_snapshot,
            on_snapshot=self._set_last_snapshot,
            decision_client=self.decision_client,
            decision_model=self.settings.decision_model,
            frame_cache=self.frame_cache,
        )
        self.planner = PlanRunner(
            actions=self.actions,
            readonly=self.readonly,
            driver=self.driver,
            gate=self.gate,
            media=self.media,
            recorder=self.recorder,
            decision_client=self.decision_client,
            decision_model=self.settings.decision_model,
            frame_cache=self.frame_cache,
        )

    def _set_last_snapshot(self, snap: ObservationSnapshot) -> None:
        self._last_snapshot = snap

    def _get_last_snapshot(self) -> ObservationSnapshot | None:
        return self._last_snapshot

    def _check_loop_fingerprint(self, tool: str, target_key: str, frame_sha256: str) -> dict[str, Any] | None:
        fp = (tool, target_key, frame_sha256)
        self._fingerprints.append(fp)
        count = sum(1 for item in self._fingerprints if item == fp)
        if count >= self.settings.loop_repeat_threshold:
            return {
                "repeated_count": count,
                "tool": tool,
                "target": target_key,
                "advice": "同一动作在相同画面下已连续重复多次且未产生变化，建议换策略、滑动、观察细节或调用 need_human。",
            }
        return None

    def _check_budget(self) -> dict[str, Any] | None:
        totals = self.store.get_session_totals(self.session_id)
        if self.settings.max_session_steps > 0 and totals["tool_calls"] >= self.settings.max_session_steps:
            return {
                "kind": "max_steps",
                "tool_calls": totals["tool_calls"],
                "limit": self.settings.max_session_steps,
                "message": f"已达到单会话最大操作步数上限 ({self.settings.max_session_steps})",
            }
        if self.settings.max_session_cost_usd > 0 and totals["cost_usd"] >= self.settings.max_session_cost_usd:
            return {
                "kind": "max_cost",
                "cost_usd": totals["cost_usd"],
                "limit": self.settings.max_session_cost_usd,
                "message": f"已达到单会话模型费用上限 (${self.settings.max_session_cost_usd:.4f})",
            }
        return None

    def doctor(self, *, probe_gemini: bool = False) -> dict[str, Any]:
        """Run non-destructive end-to-end health diagnostics (secrets are never printed)."""
        config_info = self.settings.to_public_dict()
        device_health = self.driver.check_health()

        gemini_health: dict[str, Any] = {
            "configured": config_info["gemini_api_key_source"] != "missing",
            "key_source": config_info["gemini_api_key_source"],
            "model": self.settings.decision_model,
        }
        if probe_gemini:
            gemini_health["live_probe"] = self.decision_client.health_probe()

        kb_shipped = (
            sorted(p.name for p in (self.settings.knowledge_base_dir / "shipped").glob("*.md"))
            if (self.settings.knowledge_base_dir / "shipped").is_dir()
            else []
        )
        ok_core = bool(device_health.get("adb_ok", device_health.get("ok", False))) and bool(
            gemini_health["configured"]
        )
        return {
            "ok": ok_core,
            "session_id": self.session_id,
            "root_run_id": self.root_run_id,
            "config": config_info,
            "device": device_health,
            "gemini": gemini_health,
            "locators": self.locators.available_backends(),
            "text_input_methods": self.text_inputs.available_methods(),
            "pre_tap_check": self.actions.pre_tap_check.name,
            "knowledge_base_shipped": kb_shipped,
            "db_path": str(self.settings.db_path),
            "media_dir": str(self.settings.media_dir),
        }

    def export_report(self, output_path: Path, *, session_id: str | None = None) -> Path:
        return export_session_html_report(
            self.store,
            self.media,
            output_path,
            session_id=session_id or self.session_id,
        )

    @contextmanager
    def record_screen(
        self,
        output_path: Path,
        *,
        bit_rate: int = 6_000_000,
        time_limit_s: int = 180,
        show_touches: bool = True,
    ) -> Iterator[dict[str, Any]]:
        """Record the bound physical display into an MP4 file for direct visual playback."""
        meta = self.driver.start_screen_recording(
            bit_rate=bit_rate,
            time_limit_s=time_limit_s,
            show_touches=show_touches,
        )
        result: dict[str, Any] = {"start": meta, "stop": None}
        try:
            yield result
        finally:
            result["stop"] = self.driver.stop_screen_recording(Path(output_path))

    def _safe_close_driver(self) -> None:
        close_fn = getattr(self.driver, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    def close(self) -> None:
        self._safe_close_driver()
        self.store.close()
