"""Shared thread-safe Vertex AI Gemini 4 SSE streaming client and env-file loader for benchmarks.

Kept strictly independent of `toco.hosts.mcp_server` so it loads cleanly in any benchmark venv
(including MobileWorld's `mcp==1.9.4` environment and AndroidWorld's `mcp==2.x` environment).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import random
import threading
import time
from typing import Any

import requests


def load_env_file_in_memory(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE file without exporting secrets into os.environ."""
    data: dict[str, str] = {}
    if not path.is_file():
        raise FileNotFoundError(f"Keys file not found: {path}")
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def _normalize_proxy_url(proxy_url: str | None) -> str:
    """Validate optional HTTP(S) proxy URL for Vertex AI calls (rejects socks5:// to match REST+OAuth)."""
    raw = (proxy_url or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if not (low.startswith("http://") or low.startswith("https://")):
        raise ValueError(
            f"Unsupported Vertex proxy URL scheme: {raw!r}. Use http:// or https:// (e.g. http://127.0.0.1:17893)."
        )
    return raw


class _TimeoutSession(requests.Session):
    """Requests Session enforcing connect/read timeout ceiling and optional fail-closed HTTP(S) proxy."""

    def __init__(self, timeout_s: float = 15.0, proxy_url: str = ""):
        super().__init__()
        self._timeout_s = float(timeout_s)
        self._proxy_url = _normalize_proxy_url(proxy_url)
        if self._proxy_url:
            self.trust_env = False
            self.proxies = {"http": self._proxy_url, "https": self._proxy_url}

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> requests.Response:
        cur = kwargs.get("timeout")
        if cur is None:
            kwargs["timeout"] = self._timeout_s
        elif isinstance(cur, (int, float)):
            kwargs["timeout"] = min(float(cur), self._timeout_s)
        if self._proxy_url:
            kwargs["proxies"] = {"http": self._proxy_url, "https": self._proxy_url}
        return super().request(method, url, *args, **kwargs)


class VertexTokenManager:
    """Thread-safe GCP ADC bearer token manager shared across parallel workers."""

    def __init__(
        self,
        *,
        credentials_file: str | None = None,
        refresh_timeout_s: float = 15.0,
        proxy_url: str = "",
    ):
        import google.auth
        import google.auth.transport.requests

        self._lock = threading.Lock()
        self._req_cls = google.auth.transport.requests.Request
        self._refresh_timeout_s = max(3.0, float(refresh_timeout_s))
        self.proxy_url = _normalize_proxy_url(proxy_url)
        self._req = self._new_request()
        if credentials_file:
            # Load strictly from the specified file: zero global os.environ mutation,
            # zero fallback to ambient gcloud ADC, and zero GCE metadata network probes.
            self._creds, self.detected_project = google.auth.load_credentials_from_file(
                credentials_file,
                scopes=["https://www.googleapis.com/auth/cloud-platform"],
            )
        else:
            self._creds, self.detected_project = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"]
            )

    def _new_request(self) -> Any:
        timeout_s = float(getattr(self, "_refresh_timeout_s", 15.0))
        proxy_url = str(getattr(self, "proxy_url", "") or "")
        try:
            return self._req_cls(session=_TimeoutSession(timeout_s, proxy_url=proxy_url))
        except TypeError:
            return self._req_cls()

    def get_token(self, *, max_attempts: int = 4, force_refresh: bool = False) -> str:
        with self._lock:
            if not force_refresh and self._creds.valid and self._creds.token:
                return str(self._creds.token)
            if force_refresh:
                self._req = self._new_request()
            last_exc: Exception | None = None
            for attempt in range(max(1, int(max_attempts))):
                try:
                    self._creds.refresh(self._req)
                    if self._creds.token:
                        return str(self._creds.token)
                    last_exc = RuntimeError("OAuth2 refresh returned empty token")
                except Exception as exc:
                    last_exc = exc
                    # Rebuild Request/Session so a broken TLS socket is never reused
                    self._req = self._new_request()
                if attempt < max_attempts - 1:
                    time.sleep(min(8.0, 0.5 * (2**attempt)) + random.uniform(0.05, 0.35))
            raise requests.ConnectionError(
                f"Failed to refresh GCP OAuth2 token after {max_attempts} attempts: {last_exc}"
            ) from last_exc


def _parse_retry_after_s(resp: Any) -> float | None:
    """Parse numeric Retry-After header (seconds), clamped to [0.5, 60.0]."""
    headers = getattr(resp, "headers", None)
    if not headers:
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    try:
        val = float(str(raw).strip())
        if val > 0:
            return max(0.5, min(60.0, val))
    except (TypeError, ValueError):
        return None
    return None


def _extract_sse_inline_error(chunks: list[dict[str, Any]]) -> tuple[int | None, str] | None:
    """Detect inline JSON `{\"error\": {...}}` payloads inside an HTTP 200 SSE stream."""
    for ch in chunks:
        if not isinstance(ch, dict):
            continue
        err = ch.get("error")
        if isinstance(err, dict):
            code = err.get("code")
            try:
                code_int = int(code) if code is not None else None
            except (TypeError, ValueError):
                code_int = None
            status = str(err.get("status") or "")
            msg = str(err.get("message") or err)[:400]
            return code_int, f"SSE inline error ({code_int or status}): {msg}"
    return None


def _merge_sse_chunks(chunks: list[dict[str, Any]]) -> dict[str, Any]:
    """Assemble Vertex AI `:streamGenerateContent?alt=sse` chunks into a standard response dict.

    Preserves `thoughtSignature`, `functionCall`, `thought` flags, `finishReason`, and final
    `usageMetadata` identically to non-streaming `:generateContent`.
    """
    merged_parts: list[dict[str, Any]] = []
    usage: dict[str, Any] = {}
    role = "model"
    finish_reason: str | None = None
    safety_ratings: Any = None
    extra_cand: dict[str, Any] = {}

    for chunk in chunks:
        um = chunk.get("usageMetadata")
        if isinstance(um, dict):
            usage.update(um)
        cands = chunk.get("candidates")
        if not isinstance(cands, list) or not cands:
            continue
        c0 = cands[0]
        if not isinstance(c0, dict):
            continue
        if c0.get("finishReason"):
            finish_reason = c0["finishReason"]
        if c0.get("safetyRatings") is not None:
            safety_ratings = c0["safetyRatings"]
        for k in ("avgLogprobs", "groundingMetadata", "citationMetadata"):
            if k in c0:
                extra_cand[k] = c0[k]
        content = c0.get("content")
        if not isinstance(content, dict):
            continue
        if content.get("role"):
            role = str(content["role"])
        for raw_part in content.get("parts") or []:
            if not isinstance(raw_part, dict):
                continue
            part = dict(raw_part)
            if set(part.keys()) == {"text"} and part["text"] == "":
                continue
            is_text_only = (
                "text" in part
                and "functionCall" not in part
                and set(part.keys()) <= {"text", "thought", "thoughtSignature"}
            )
            if is_text_only and merged_parts:
                prev = merged_parts[-1]
                prev_text_only = (
                    "text" in prev
                    and "functionCall" not in prev
                    and "thoughtSignature" not in prev
                    and set(prev.keys()) <= {"text", "thought"}
                )
                if prev_text_only and bool(prev.get("thought")) == bool(part.get("thought")):
                    prev["text"] = f"{prev['text']}{part['text']}"
                    if "thoughtSignature" in part:
                        prev["thoughtSignature"] = part["thoughtSignature"]
                    continue
            merged_parts.append(part)

    cand_out: dict[str, Any] = {
        "content": {"role": role, "parts": merged_parts},
        **extra_cand,
    }
    if finish_reason is not None:
        cand_out["finishReason"] = finish_reason
    if safety_ratings is not None:
        cand_out["safetyRatings"] = safety_ratings

    out: dict[str, Any] = {"candidates": [cand_out]}
    if usage:
        out["usageMetadata"] = usage
    return out


class VertexGemini4Client:
    """Thread-safe Vertex AI REST client for `gemini-4-hydrogen` (SSE streaming by default)."""

    def __init__(
        self,
        *,
        project: str,
        token_manager: VertexTokenManager,
        model: str = "gemini-4-hydrogen",
        location: str = "global",
        thinking_level: str = "MEDIUM",
        max_output_tokens: int = 16384,
        timeout_s: float = 45.0,
        stream: bool = True,
        default_max_attempts: int = 10,
        shared_request_type: str = "",
        proxy_url: str = "",
    ):
        self.project = project
        self.token_manager = token_manager
        self.model = model
        self.location = location
        self.thinking_level = thinking_level
        self.max_output_tokens = int(max_output_tokens)
        self.timeout_s = float(timeout_s)
        self.stream = bool(stream)
        self.default_max_attempts = max(1, int(default_max_attempts))
        self.proxy_url = _normalize_proxy_url(proxy_url)
        tm_proxy = str(getattr(token_manager, "proxy_url", "") or "")
        if self.proxy_url and tm_proxy != self.proxy_url:
            raise ValueError(
                "VertexGemini4Client and VertexTokenManager must share the exact same proxy_url "
                "so both OAuth token refresh and API inference are fail-closed through the proxy."
            )
        norm_srt = (shared_request_type or "").strip().lower()
        if norm_srt in ("", "none", "standard", "default"):
            self.shared_request_type = ""
        elif norm_srt == "flex":
            self.shared_request_type = "flex"
        else:
            raise ValueError(
                f"Unsupported Vertex shared_request_type: {shared_request_type!r}. "
                "Supported: 'flex' or ''/'standard'."
            )
        self._local = threading.local()

    @property
    def url(self) -> str:
        host = (
            "aiplatform.googleapis.com"
            if self.location == "global"
            else f"{self.location}-aiplatform.googleapis.com"
        )
        method = "streamGenerateContent?alt=sse" if self.stream else "generateContent"
        return (
            f"https://{host}/v1/projects/{self.project}/locations/{self.location}"
            f"/publishers/google/models/{self.model}:{method}"
        )

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            if self.proxy_url:
                sess.trust_env = False
                sess.proxies = {"http": self.proxy_url, "https": self.proxy_url}
            self._local.session = sess
        return sess

    def _reset_session(self) -> None:
        sess = getattr(self._local, "session", None)
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass
            self._local.session = None

    def _fetch_token(self, *, force_refresh: bool = False) -> str:
        if force_refresh:
            try:
                return str(self.token_manager.get_token(force_refresh=True))
            except TypeError:
                return str(self.token_manager.get_token())
        return str(self.token_manager.get_token())

    def generate(
        self,
        *,
        contents: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        system_instruction: str,
        max_attempts: int | None = None,
    ) -> dict[str, Any]:
        attempts_limit = max(1, int(max_attempts if max_attempts is not None else self.default_max_attempts))
        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_instruction}]},
            "contents": contents,
            "tools": tools,
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": self.max_output_tokens,
                "thinkingConfig": {
                    "thinkingLevel": self.thinking_level,
                    "includeThoughts": True,
                },
            },
        }
        raw_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        payload_kb = round(len(raw_body) / 1024.0, 1)
        last_err = ""
        attempt_details: list[dict[str, Any]] = []
        t_all = time.perf_counter()
        connect_timeout = min(15.0, self.timeout_s)
        force_refresh_next = False
        auth_401_retries = 0
        for attempt in range(attempts_limit):
            sess = self._session()
            t0 = time.perf_counter()
            entry: dict[str, Any] = {"attempt": attempt + 1}
            retry_after_s: float | None = None
            try:
                token = self._fetch_token(force_refresh=force_refresh_next)
                force_refresh_next = False
                req_headers = {
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                }
                if self.shared_request_type == "flex":
                    req_headers["X-Vertex-AI-LLM-Request-Type"] = "shared"
                    req_headers["X-Vertex-AI-LLM-Shared-Request-Type"] = "flex"
                post_kwargs: dict[str, Any] = {
                    "headers": req_headers,
                    "data": raw_body,
                    "stream": self.stream,
                    "timeout": (connect_timeout, self.timeout_s),
                }
                if self.proxy_url:
                    post_kwargs["proxies"] = {"http": self.proxy_url, "https": self.proxy_url}
                resp = sess.post(self.url, **post_kwargs)
                entry["http_status"] = resp.status_code
                if resp.status_code == 200:
                    ttfb_ms: float | None = None
                    if self.stream:
                        chunks: list[dict[str, Any]] = []
                        try:
                            for raw_bytes in resp.iter_lines(decode_unicode=False):
                                if not raw_bytes:
                                    continue
                                raw_line = (
                                    raw_bytes.decode("utf-8")
                                    if isinstance(raw_bytes, (bytes, bytearray))
                                    else str(raw_bytes)
                                )
                                if not raw_line.startswith("data:"):
                                    continue
                                js = raw_line[5:].strip()
                                if not js or js == "[DONE]":
                                    continue
                                if ttfb_ms is None:
                                    ttfb_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                                chunks.append(json.loads(js))
                        finally:
                            resp.close()
                        req_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                        entry["req_ms"] = req_ms
                        if ttfb_ms is not None:
                            entry["ttfb_ms"] = ttfb_ms
                        entry["chunks"] = len(chunks)
                        inline_err = _extract_sse_inline_error(chunks)
                        if inline_err is not None:
                            err_code, err_msg = inline_err
                            last_err = err_msg
                            entry["error"] = last_err[:200]
                            self._reset_session()
                            if err_code == 401 and auth_401_retries < 2:
                                auth_401_retries += 1
                                force_refresh_next = True
                            elif err_code not in (None, 429, 500, 502, 503, 504):
                                attempt_details.append(entry)
                                return {
                                    "ok": False,
                                    "http_status": err_code or 200,
                                    "latency_ms": round((time.perf_counter() - t_all) * 1000.0, 1),
                                    "req_ms": req_ms,
                                    "attempts": len(attempt_details),
                                    "payload_kb": payload_kb,
                                    "attempt_details": attempt_details,
                                    "error": last_err,
                                }
                        elif not chunks:
                            last_err = "Empty SSE stream from Vertex AI"
                            entry["error"] = last_err
                            self._reset_session()
                        else:
                            data = _merge_sse_chunks(chunks)
                            c0 = (data.get("candidates") or [{}])[0]
                            if c0.get("finishReason") is None:
                                last_err = "Truncated SSE stream (missing finishReason)"
                                entry["error"] = last_err
                                self._reset_session()
                            else:
                                attempt_details.append(entry)
                                return {
                                    "ok": True,
                                    "http_status": 200,
                                    "latency_ms": round((time.perf_counter() - t_all) * 1000.0, 1),
                                    "req_ms": req_ms,
                                    "ttfb_ms": ttfb_ms if ttfb_ms is not None else req_ms,
                                    "attempts": len(attempt_details),
                                    "payload_kb": payload_kb,
                                    "traffic_type": str((data.get("usageMetadata") or {}).get("trafficType") or ""),
                                    "attempt_details": attempt_details,
                                    "data": data,
                                }
                    else:
                        data = resp.json()
                        req_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                        entry["req_ms"] = req_ms
                        attempt_details.append(entry)
                        return {
                            "ok": True,
                            "http_status": 200,
                            "latency_ms": round((time.perf_counter() - t_all) * 1000.0, 1),
                            "req_ms": req_ms,
                            "ttfb_ms": req_ms,
                            "attempts": len(attempt_details),
                            "payload_kb": payload_kb,
                            "traffic_type": str((data.get("usageMetadata") or {}).get("trafficType") or ""),
                            "attempt_details": attempt_details,
                            "data": data,
                        }
                else:
                    req_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    entry["req_ms"] = req_ms
                    retry_after_s = _parse_retry_after_s(resp)
                    err_text = resp.text[:500]
                    resp.close()
                    last_err = f"HTTP {resp.status_code}: {err_text}"
                    entry["error"] = last_err[:200]
                    if resp.status_code == 401 and auth_401_retries < 2:
                        auth_401_retries += 1
                        force_refresh_next = True
                        self._reset_session()
                    elif resp.status_code not in (429, 500, 502, 503, 504):
                        attempt_details.append(entry)
                        return {
                            "ok": False,
                            "http_status": resp.status_code,
                            "latency_ms": round((time.perf_counter() - t_all) * 1000.0, 1),
                            "req_ms": req_ms,
                            "attempts": len(attempt_details),
                            "payload_kb": payload_kb,
                            "attempt_details": attempt_details,
                            "error": last_err,
                        }
                    elif resp.status_code >= 500:
                        self._reset_session()
            except (requests.RequestException, ValueError) as exc:
                entry["req_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
                last_err = f"{type(exc).__name__}: {exc}"
                entry["error"] = last_err[:200]
                self._reset_session()
            if attempt < attempts_limit - 1:
                if retry_after_s is not None:
                    sleep_s = retry_after_s + random.uniform(0.1, 0.5)
                elif force_refresh_next:
                    sleep_s = 0.25
                else:
                    sleep_s = min(30.0, (2 ** min(attempt, 4)) * 1.5) + random.uniform(0.2, 1.0)
                entry["backoff_ms"] = round(sleep_s * 1000.0, 1)
                attempt_details.append(entry)
                time.sleep(sleep_s)
            else:
                attempt_details.append(entry)
        return {
            "ok": False,
            "http_status": attempt_details[-1].get("http_status") if attempt_details else None,
            "latency_ms": round((time.perf_counter() - t_all) * 1000.0, 1),
            "req_ms": attempt_details[-1].get("req_ms", 0.0) if attempt_details else 0.0,
            "attempts": len(attempt_details),
            "payload_kb": payload_kb,
            "attempt_details": attempt_details,
            "error": last_err,
        }


class AIStudioGeminiClient:
    """Thread-safe Google AI Studio (`generativelanguage.googleapis.com`) REST client.

    Supports both Gemini and Gemma 4 (e.g. `gemma-4-31b-it`) models via SSE streaming with
    automatic retry on 429/5xx demand spikes and truncated SSE streams.
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gemma-4-31b-it",
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        thinking_level: str | None = "MEDIUM",
        max_output_tokens: int = 16384,
        timeout_s: float = 90.0,
        stream: bool = True,
        default_max_attempts: int = 10,
    ):
        self.api_key = str(api_key).strip()
        self.model = str(model).strip().removeprefix("models/")
        self.base_url = str(base_url).rstrip("/")
        self.thinking_level = (thinking_level or "").strip().upper() or None
        self.max_output_tokens = int(max_output_tokens)
        self.timeout_s = float(timeout_s)
        self.stream = bool(stream)
        self.default_max_attempts = max(1, int(default_max_attempts))
        self._local = threading.local()

    @property
    def url(self) -> str:
        method = "streamGenerateContent?alt=sse" if self.stream else "generateContent"
        return f"{self.base_url}/models/{self.model}:{method}"

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            if self.proxy_url:
                sess.trust_env = False
                sess.proxies = {"http": self.proxy_url, "https": self.proxy_url}
            self._local.session = sess
        return sess

    def _reset_session(self) -> None:
        sess = getattr(self._local, "session", None)
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass
            self._local.session = None

    def _build_generation_config(self) -> dict[str, Any]:
        cfg: dict[str, Any] = {
            "temperature": 0.0,
            "maxOutputTokens": self.max_output_tokens,
        }
        # Gemma 4 supports `includeThoughts` but rejects `thinkingLevel` with HTTP 400.
        if self.model.lower().startswith("gemma-"):
            cfg["thinkingConfig"] = {"includeThoughts": True}
        elif self.thinking_level:
            cfg["thinkingConfig"] = {
                "thinkingLevel": self.thinking_level,
                "includeThoughts": True,
            }
        return cfg

    def generate(
        self,
        *,
        contents: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        system_instruction: str,
        max_attempts: int | None = None,
    ) -> dict[str, Any]:
        attempts_limit = max(1, int(max_attempts if max_attempts is not None else self.default_max_attempts))
        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_instruction}]},
            "contents": contents,
            "tools": tools,
            "generationConfig": self._build_generation_config(),
        }
        raw_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        payload_kb = round(len(raw_body) / 1024.0, 1)
        last_err = ""
        attempt_details: list[dict[str, Any]] = []
        t_all = time.perf_counter()
        connect_timeout = min(15.0, self.timeout_s)
        for attempt in range(attempts_limit):
            sess = self._session()
            t0 = time.perf_counter()
            entry: dict[str, Any] = {"attempt": attempt + 1}
            try:
                resp = sess.post(
                    self.url,
                    headers={
                        "x-goog-api-key": self.api_key,
                        "Content-Type": "application/json",
                    },
                    data=raw_body,
                    stream=self.stream,
                    timeout=(connect_timeout, self.timeout_s),
                )
                entry["http_status"] = resp.status_code
                if resp.status_code == 200:
                    ttfb_ms: float | None = None
                    if self.stream:
                        chunks: list[dict[str, Any]] = []
                        try:
                            for raw_bytes in resp.iter_lines(decode_unicode=False):
                                if not raw_bytes:
                                    continue
                                raw_line = (
                                    raw_bytes.decode("utf-8")
                                    if isinstance(raw_bytes, (bytes, bytearray))
                                    else str(raw_bytes)
                                )
                                if not raw_line.startswith("data:"):
                                    continue
                                js = raw_line[5:].strip()
                                if not js or js == "[DONE]":
                                    continue
                                if ttfb_ms is None:
                                    ttfb_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                                chunks.append(json.loads(js))
                        finally:
                            resp.close()
                        req_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                        entry["req_ms"] = req_ms
                        if ttfb_ms is not None:
                            entry["ttfb_ms"] = ttfb_ms
                        entry["chunks"] = len(chunks)
                        inline_err = _extract_sse_inline_error(chunks)
                        if inline_err is not None:
                            err_code, err_msg = inline_err
                            last_err = err_msg
                            entry["error"] = last_err[:200]
                            self._reset_session()
                            if err_code not in (None, 429, 500, 502, 503, 504):
                                attempt_details.append(entry)
                                return {
                                    "ok": False,
                                    "http_status": err_code or 200,
                                    "latency_ms": round((time.perf_counter() - t_all) * 1000.0, 1),
                                    "req_ms": req_ms,
                                    "attempts": len(attempt_details),
                                    "payload_kb": payload_kb,
                                    "attempt_details": attempt_details,
                                    "error": last_err,
                                }
                        elif not chunks:
                            last_err = "Empty SSE stream from AI Studio"
                            entry["error"] = last_err
                            self._reset_session()
                        else:
                            data = _merge_sse_chunks(chunks)
                            c0 = (data.get("candidates") or [{}])[0]
                            if c0.get("finishReason") is None:
                                last_err = "Truncated SSE stream (missing finishReason)"
                                entry["error"] = last_err
                                self._reset_session()
                            else:
                                attempt_details.append(entry)
                                return {
                                    "ok": True,
                                    "http_status": 200,
                                    "latency_ms": round((time.perf_counter() - t_all) * 1000.0, 1),
                                    "req_ms": req_ms,
                                    "ttfb_ms": ttfb_ms if ttfb_ms is not None else req_ms,
                                    "attempts": len(attempt_details),
                                    "payload_kb": payload_kb,
                                    "traffic_type": str((data.get("usageMetadata") or {}).get("trafficType") or ""),
                                    "attempt_details": attempt_details,
                                    "data": data,
                                }
                    else:
                        data = resp.json()
                        req_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                        entry["req_ms"] = req_ms
                        attempt_details.append(entry)
                        return {
                            "ok": True,
                            "http_status": 200,
                            "latency_ms": round((time.perf_counter() - t_all) * 1000.0, 1),
                            "req_ms": req_ms,
                            "ttfb_ms": req_ms,
                            "attempts": len(attempt_details),
                            "payload_kb": payload_kb,
                            "traffic_type": str((data.get("usageMetadata") or {}).get("trafficType") or ""),
                            "attempt_details": attempt_details,
                            "data": data,
                        }
                else:
                    req_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    entry["req_ms"] = req_ms
                    err_text = resp.text[:500]
                    resp.close()
                    last_err = f"HTTP {resp.status_code}: {err_text}"
                    entry["error"] = last_err[:200]
                    if resp.status_code not in (429, 500, 502, 503, 504):
                        attempt_details.append(entry)
                        return {
                            "ok": False,
                            "http_status": resp.status_code,
                            "latency_ms": round((time.perf_counter() - t_all) * 1000.0, 1),
                            "req_ms": req_ms,
                            "attempts": len(attempt_details),
                            "payload_kb": payload_kb,
                            "attempt_details": attempt_details,
                            "error": last_err,
                        }
                    if resp.status_code >= 500:
                        self._reset_session()
            except (requests.RequestException, ValueError) as exc:
                entry["req_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
                last_err = f"{type(exc).__name__}: {exc}"
                entry["error"] = last_err[:200]
                self._reset_session()
            if attempt < attempts_limit - 1:
                sleep_s = min(30.0, (2 ** min(attempt, 4)) * 1.5) + random.uniform(0.3, 1.5)
                entry["backoff_ms"] = round(sleep_s * 1000.0, 1)
                attempt_details.append(entry)
                time.sleep(sleep_s)
            else:
                attempt_details.append(entry)
        return {
            "ok": False,
            "http_status": attempt_details[-1].get("http_status") if attempt_details else None,
            "latency_ms": round((time.perf_counter() - t_all) * 1000.0, 1),
            "req_ms": attempt_details[-1].get("req_ms", 0.0) if attempt_details else 0.0,
            "attempts": len(attempt_details),
            "payload_kb": payload_kb,
            "attempt_details": attempt_details,
            "error": last_err,
        }
