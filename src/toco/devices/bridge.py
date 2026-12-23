"""LAN HTTP Clipboard & File Bridge client (shared by ADB and Hardware drivers).

Always bypasses macOS system proxies via `urllib.request.ProxyHandler({})`.
Never logs or returns the Bearer token.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

from toco.core.types import BridgeError, TocoValidationError

_SAFE_FILENAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,80}$")


class ClipboardBridgeClient:
    """Talks to `dev.autophone.clipboardbridge` over direct LAN HTTP (port 8765)."""

    def __init__(self, endpoint: str, token: str | None = None, *, timeout_s: float = 8.0):
        self.endpoint = endpoint.rstrip("/")
        self._token = token
        self.timeout_s = float(timeout_s)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @property
    def has_token(self) -> bool:
        return bool(self._token)

    def set_token(self, token: str) -> None:
        self._token = token.strip()

    def health(self) -> dict[str, Any]:
        req = urllib.request.Request(f"{self.endpoint}/health", method="GET")
        t0 = time.perf_counter()
        try:
            with self._opener.open(req, timeout=min(self.timeout_s, 4.0)) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = resp.status
        except (OSError, urllib.error.URLError) as exc:
            return {
                "ok": False,
                "endpoint": self.endpoint,
                "error": f"{type(exc).__name__}: {exc}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {"raw": raw[:300]}
        return {
            "ok": status == 200,
            "http_status": status,
            "endpoint": self.endpoint,
            "response": payload,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    def set_clipboard(self, text: str, *, request_id: str | None = None) -> dict[str, Any]:
        if not self._token:
            raise BridgeError(
                "Clipboard bridge Bearer token is missing. Run `toco bridge sync-token` or set TOCO_BRIDGE_TOKEN."
            )
        req_id = request_id or f"toco-{uuid.uuid4().hex[:10]}"
        body = json.dumps({"id": req_id, "text": text}, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._token}",
        }
        req = urllib.request.Request(f"{self.endpoint}/clipboard/set", data=body, headers=headers, method="POST")
        t0 = time.perf_counter()
        try:
            with self._opener.open(req, timeout=self.timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = resp.status
        except urllib.error.HTTPError as exc:
            raise BridgeError(f"Clipboard bridge HTTP {exc.code} from {self.endpoint}/clipboard/set") from exc
        except (OSError, urllib.error.URLError) as exc:
            raise BridgeError(
                f"Cannot reach clipboard bridge at {self.endpoint} ({type(exc).__name__}: {exc}). "
                "Run `toco bridge start` or open Clipboard Bridge Lab on the phone."
            ) from exc

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise BridgeError(f"Invalid JSON from clipboard bridge (HTTP {status}): {raw[:200]}") from exc

        if not data.get("ok") or data.get("id") != req_id:
            raise BridgeError(f"Clipboard bridge ACK mismatch: expected id={req_id}, got {data}")

        return {
            "ok": True,
            "request_id": req_id,
            "length": len(text),
            "latency_ms": latency_ms,
            "bridge_response": data,
        }

    def clear_clipboard(self) -> dict[str, Any]:
        return self.set_clipboard("", request_id=f"toco-clear-{uuid.uuid4().hex[:8]}")

    def upload_file(self, local_path: Path, remote_name: str) -> dict[str, Any]:
        if not self._token:
            raise BridgeError("Clipboard bridge Bearer token is missing.")
        if not _SAFE_FILENAME_RE.fullmatch(remote_name):
            raise TocoValidationError(f"Invalid remote file name: {remote_name!r}")
        payload = Path(local_path).read_bytes()
        if len(payload) > 2 * 1024 * 1024:
            raise TocoValidationError("Bridge file upload exceeds 2 MiB limit")
        req = urllib.request.Request(
            f"{self.endpoint}/files/{remote_name}",
            data=payload,
            headers={"Authorization": f"Bearer {self._token}"},
            method="PUT",
        )
        try:
            with self._opener.open(req, timeout=max(self.timeout_s, 15.0)) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, ValueError) as exc:
            raise BridgeError(f"Bridge upload failed for {remote_name!r}: {exc}") from exc

    def download_file(self, remote_name: str, output_path: Path) -> dict[str, Any]:
        if not self._token:
            raise BridgeError("Clipboard bridge Bearer token is missing.")
        if not _SAFE_FILENAME_RE.fullmatch(remote_name):
            raise TocoValidationError(f"Invalid remote file name: {remote_name!r}")
        req = urllib.request.Request(
            f"{self.endpoint}/files/{remote_name}",
            headers={"Authorization": f"Bearer {self._token}"},
            method="GET",
        )
        try:
            with self._opener.open(req, timeout=max(self.timeout_s, 15.0)) as resp:
                raw = resp.read()
        except (OSError, urllib.error.URLError, ValueError) as exc:
            raise BridgeError(f"Bridge download failed for {remote_name!r}: {exc}") from exc
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(raw)
        return {"ok": True, "bytes": len(raw), "output": str(out)}
