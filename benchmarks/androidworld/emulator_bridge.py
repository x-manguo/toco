"""Emulator gRPC clipboard adapter plugging into Toco's AdbDriver.

Implements the exact same duck-typed interface as `ClipboardBridgeClient`
(`set_clipboard`, `clear_clipboard`, `health`, `has_token`) over Android
Emulator's built-in `EmulatorController` gRPC endpoint (`-grpc <port>`),
supporting full UTF-8 (Unicode umlauts like `Schönberg`, Chinese, emojis,
multiline notes, `$`, quotes) with zero extra APK installation.
"""
from __future__ import annotations

import threading
import time
from typing import Any
import uuid


class EmulatorGrpcClipboard:
    """Thread-safe clipboard bridge backed by Android Emulator gRPC `setClipboard`."""

    def __init__(self, grpc_port: int, *, host: str = "localhost", timeout_s: float = 10.0):
        self.host = host
        self.grpc_port = int(grpc_port)
        self.timeout_s = float(timeout_s)
        self._lock = threading.Lock()
        self._channel: Any = None
        self._stub: Any = None

    @property
    def has_token(self) -> bool:
        return True

    def _ensure_stub(self) -> Any:
        if self._stub is not None:
            return self._stub
        import grpc
        from android_env.proto import emulator_controller_pb2_grpc

        self._channel = grpc.insecure_channel(f"{self.host}:{self.grpc_port}")
        self._stub = emulator_controller_pb2_grpc.EmulatorControllerStub(self._channel)
        return self._stub

    def set_clipboard(self, text: str, *, request_id: str | None = None) -> dict[str, Any]:
        from android_env.proto import emulator_controller_pb2

        req_id = request_id or f"emu-clip-{uuid.uuid4().hex[:10]}"
        t0 = time.perf_counter()
        with self._lock:
            stub = self._ensure_stub()
            stub.setClipboard(
                emulator_controller_pb2.ClipData(text=str(text)),
                timeout=self.timeout_s,
            )
        return {
            "ok": True,
            "backend": "emulator_grpc",
            "grpc_port": self.grpc_port,
            "request_id": req_id,
            "length": len(text),
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    def get_clipboard(self) -> str | None:
        from google.protobuf import empty_pb2

        try:
            with self._lock:
                stub = self._ensure_stub()
                clip = stub.getClipboard(empty_pb2.Empty(), timeout=min(self.timeout_s, 4.0))
            return str(getattr(clip, "text", ""))
        except Exception:
            return None

    def clear_clipboard(self) -> dict[str, Any]:
        return self.set_clipboard("", request_id=f"emu-clear-{uuid.uuid4().hex[:8]}")

    def health(self) -> dict[str, Any]:
        from google.protobuf import empty_pb2

        t0 = time.perf_counter()
        try:
            with self._lock:
                stub = self._ensure_stub()
                stub.getClipboard(empty_pb2.Empty(), timeout=min(self.timeout_s, 4.0))
            return {
                "ok": True,
                "backend": "emulator_grpc",
                "endpoint": f"{self.host}:{self.grpc_port}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        except Exception as exc:
            return {
                "ok": False,
                "backend": "emulator_grpc",
                "endpoint": f"{self.host}:{self.grpc_port}",
                "error": f"{type(exc).__name__}: {exc}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

    def close(self) -> None:
        with self._lock:
            if self._channel is not None:
                try:
                    self._channel.close()
                except Exception:
                    pass
                self._channel = None
                self._stub = None
