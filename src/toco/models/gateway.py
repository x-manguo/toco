"""Thread-safe Gemini Decisions API gateway with smooth pacing & jittered retry backoff.

Ported from verified `benchmark/v3/api_utils.py`. Secrets never leave process memory.
"""
from __future__ import annotations

from collections import deque
import hashlib
import http.client
import json
import random
import threading
import time
from typing import Any, Callable, Protocol

from toco.core.types import ModelGatewayError

GEMINI_HOST = "generativelanguage.googleapis.com"
DECISION_INPUT_PRICE_PER_MILLION = 0.10
DECISION1_INPUT_PRICE_PER_MILLION = DECISION_INPUT_PRICE_PER_MILLION


def _digest(value: bytes | str) -> str:
    raw = value if isinstance(value, bytes) else value.encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class DecisionClient(Protocol):
    """Minimal protocol enabling clean mock injection in unit tests."""

    def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]: ...

    def health_probe(self, *, model: str = "gemini-decision-2") -> dict[str, Any]: ...


class RateLimiter:
    """Thread-safe sliding-window rate limiter with smooth burst pacing."""

    def __init__(self, max_rpm: int = 120):
        self.max_rpm = max(1, int(max_rpm))
        self._lock = threading.Lock()
        self._timestamps: deque[float] = deque()
        self._next_earliest: float = 0.0
        # Spread launches smoothly instead of firing an entire minute's burst at t=0
        self._min_gap = (60.0 / self.max_rpm) * 0.85

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                while self._timestamps and now - self._timestamps[0] >= 60.0:
                    self._timestamps.popleft()
                if len(self._timestamps) < self.max_rpm and now >= self._next_earliest:
                    self._timestamps.append(now)
                    self._next_earliest = now + self._min_gap
                    return
                wait_window = (
                    (60.0 - (now - self._timestamps[0]) + 0.05)
                    if len(self._timestamps) >= self.max_rpm
                    else 0.0
                )
                wait_gap = max(0.0, self._next_earliest - now)
                wait_s = max(wait_window, wait_gap, 0.02)
            time.sleep(min(wait_s, 2.0))


class GeminiDecisionsGateway:
    """Thread-safe persistent HTTPS client for Gemini Developer API (`/v1beta/decisions`)."""

    def __init__(
        self,
        api_key: str | None,
        *,
        key_source: str = "unknown",
        max_rpm: int = 120,
        host: str = GEMINI_HOST,
        timeout_s: float = 25.0,
        idle_reset_s: float = 10.0,
    ):
        self._api_key = api_key
        self.key_source = key_source
        self.host = host
        self.timeout_s = float(timeout_s)
        self.idle_reset_s = float(idle_reset_s)
        self.limiter = RateLimiter(max_rpm=max_rpm)
        self._local = threading.local()

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key)

    def _conn(self) -> http.client.HTTPSConnection:
        conn = getattr(self._local, "connection", None)
        last_used = float(getattr(self._local, "last_used_mono", 0.0) or 0.0)
        if conn is not None and self.idle_reset_s > 0 and last_used > 0.0:
            if (time.monotonic() - last_used) > self.idle_reset_s:
                self._reset_conn()
                conn = None
        if conn is None:
            conn = http.client.HTTPSConnection(self.host, timeout=self.timeout_s)
            self._local.connection = conn
            self._local.last_used_mono = time.monotonic()
        return conn

    def _reset_conn(self) -> None:
        conn = getattr(self._local, "connection", None)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
            self._local.connection = None
        self._local.last_used_mono = 0.0

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        max_attempts: int = 6,
    ) -> dict[str, Any]:
        if not self._api_key:
            raise ModelGatewayError(
                "GEMINI_API_KEY is not configured. Set GEMINI_API_KEY in environment or .env.local."
            )

        body = (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if payload is not None
            else None
        )
        attempts: list[dict[str, Any]] = []
        all_started = time.perf_counter()
        headers = {"x-goog-api-key": self._api_key}
        if body is not None:
            headers["Content-Type"] = "application/json"

        quick_reconnected = False
        skip_rate_limit = False
        for attempt in range(max_attempts):
            if not skip_rate_limit:
                self.limiter.acquire()
            skip_rate_limit = False
            started = time.perf_counter()
            conn = self._conn()
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                self._local.last_used_mono = time.monotonic()
                status = resp.status
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = {"unparsed_response": raw.decode(errors="replace")[:3000]}
                entry: dict[str, Any] = {
                    "http_status": status,
                    "latency_ms": round((time.perf_counter() - started) * 1000.0, 2),
                }
                if status == 200:
                    attempts.append(entry)
                    return {
                        "api_ok": True,
                        "http_status": status,
                        "response": data,
                        "attempts": attempts,
                        "request_sha256": _digest(body if body is not None else path),
                        "latency_ms": round((time.perf_counter() - all_started) * 1000.0, 2),
                    }
                entry["error_summary"] = str(data.get("error", data))[:500]
                attempts.append(entry)
                if status not in (429, 500, 502, 503, 504):
                    return {
                        "api_ok": False,
                        "http_status": status,
                        "response": data,
                        "attempts": attempts,
                        "request_sha256": _digest(body if body is not None else path),
                        "latency_ms": round((time.perf_counter() - all_started) * 1000.0, 2),
                    }
            except (OSError, http.client.HTTPException) as err:
                attempts.append(
                    {
                        "error_type": type(err).__name__,
                        "error_detail": str(err)[:200],
                        "latency_ms": round((time.perf_counter() - started) * 1000.0, 2),
                    }
                )
                is_stale_conn = isinstance(
                    err,
                    (
                        http.client.RemoteDisconnected,
                        http.client.BadStatusLine,
                        ConnectionResetError,
                        BrokenPipeError,
                    ),
                )
                if is_stale_conn and not quick_reconnected and attempt < max_attempts - 1:
                    quick_reconnected = True
                    skip_rate_limit = True
                    self._reset_conn()
                    continue
            self._reset_conn()
            if attempt < max_attempts - 1:
                base = min(8.0, (2 ** attempt) * 1.0)
                time.sleep(base + random.uniform(0.15, 0.65))

        return {
            "api_ok": False,
            "http_status": attempts[-1].get("http_status") if attempts else None,
            "response": None,
            "attempts": attempts,
            "request_sha256": _digest(body if body is not None else path),
            "latency_ms": round((time.perf_counter() - all_started) * 1000.0, 2),
        }

    def create_decision(self, payload: dict[str, Any], *, max_attempts: int = 6) -> dict[str, Any]:
        return self._request("POST", "/v1beta/decisions", payload=payload, max_attempts=max_attempts)

    def health_probe(self, *, model: str = "gemini-decision-2") -> dict[str, Any]:
        if not self.is_configured:
            return {
                "ok": False,
                "key_source": self.key_source,
                "error": "GEMINI_API_KEY missing",
            }
        res = self.create_decision(
            {
                "model": model,
                "input": "Health check ping.",
                "questions": {
                    "ok": {"type": "noul", "instructions": "Is this a health check ping?"}
                },
            }
        )
        return {
            "ok": bool(res.get("api_ok")),
            "model": model,
            "key_source": self.key_source,
            "http_status": res.get("http_status"),
            "latency_ms": res.get("latency_ms"),
        }


def _seconds_until_next_minute(*, min_s: float = 10.0, max_s: float = 62.0) -> float:
    """Return cooldown duration aligned to the next wall-clock minute boundary."""
    rem = 60.0 - (time.time() % 60.0) + 1.0
    return max(min_s, min(max_s, rem))


class DecisionKeyPoolGateway:
    """Thread-safe priority dual-key Decision gateway (per-minute free -> paid spillover).

    Every minute, routes calls to `primary` (free tier) first with `max_attempts=1` so a
    429/TPM cap never blocks on sleep retries. On HTTP 429 (or 401/403/5xx/network error) from
    `primary`, immediately sets a cooldown and serves the same request on `fallback` (paid tier)
    with zero waiting. Once the cooldown expires, calls automatically resume trying `primary`.
    """

    def __init__(
        self,
        primary: DecisionClient,
        fallback: DecisionClient,
        *,
        cooldown_s_fn: Callable[[], float] | None = None,
        transient_cooldown_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.primary = primary
        self.fallback = fallback
        self._cooldown_s_fn = cooldown_s_fn or _seconds_until_next_minute
        self._transient_cooldown_s = max(0.0, float(transient_cooldown_s))
        self._clock = clock
        self._lock = threading.Lock()
        self._primary_cooldown_until: float = 0.0
        self._stats: dict[str, int] = {
            "primary_ok": 0,
            "primary_429": 0,
            "primary_err": 0,
            "spillovers": 0,
            "fallback_direct": 0,
            "fallback_ok": 0,
            "fallback_err": 0,
        }

    def _call_primary_once(self, payload: dict[str, Any]) -> dict[str, Any]:
        # Prefer single-shot non-sleeping probe on primary so 429 fails over immediately.
        try:
            return self.primary.create_decision(payload, max_attempts=1)  # type: ignore[call-arg]
        except TypeError:
            return self.primary.create_decision(payload)

    def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            use_primary = now >= self._primary_cooldown_until

        if use_primary:
            res = self._call_primary_once(payload)
            if res.get("api_ok"):
                with self._lock:
                    self._stats["primary_ok"] += 1
                out = dict(res)
                out["key_tier"] = "primary_free"
                return out

            status = res.get("http_status")
            if status in (401, 403, 429, 500, 502, 503, 504, None):
                if status in (401, 403):
                    cool = max(300.0, float(self._cooldown_s_fn()))
                elif status == 429:
                    cool = float(self._cooldown_s_fn())
                else:
                    cool = self._transient_cooldown_s
                now2 = self._clock()
                with self._lock:
                    if status == 429:
                        self._stats["primary_429"] += 1
                    else:
                        self._stats["primary_err"] += 1
                    self._stats["spillovers"] += 1
                    self._primary_cooldown_until = max(self._primary_cooldown_until, now2 + max(0.0, cool))

                fb = self.fallback.create_decision(payload)
                with self._lock:
                    if fb.get("api_ok"):
                        self._stats["fallback_ok"] += 1
                    else:
                        self._stats["fallback_err"] += 1
                out = dict(fb)
                out["key_tier"] = "fallback_paid_spillover"
                return out

            # Deterministic 4xx (e.g. 400 bad payload) won't succeed on fallback either.
            with self._lock:
                self._stats["primary_err"] += 1
            out = dict(res)
            out["key_tier"] = "primary_free"
            return out

        with self._lock:
            self._stats["fallback_direct"] += 1
        fb = self.fallback.create_decision(payload)
        with self._lock:
            if fb.get("api_ok"):
                self._stats["fallback_ok"] += 1
            else:
                self._stats["fallback_err"] += 1
        out = dict(fb)
        out["key_tier"] = "fallback_paid_cooldown"
        return out

    def stats(self) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            snap: dict[str, Any] = dict(self._stats)
            snap["cooldown_remaining_s"] = round(max(0.0, self._primary_cooldown_until - now), 2)
        return snap

    def health_probe(self, *, model: str = "gemini-decision-2") -> dict[str, Any]:
        try:
            p = self.primary.health_probe(model=model)
        except TypeError:
            p = self.primary.health_probe()
        try:
            f = self.fallback.health_probe(model=model)
        except TypeError:
            f = self.fallback.health_probe()
        return {
            "ok": bool(p.get("ok") or f.get("ok")),
            "model": model,
            "primary": p,
            "fallback": f,
            "stats": self.stats(),
        }
