"""Unit tests for DecisionKeyPoolGateway per-minute free -> paid spillover."""
from __future__ import annotations

import threading
from typing import Any

from toco.models.gateway import DecisionKeyPoolGateway


class _FakeClock:
    def __init__(self, t: float = 100.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class _StubGateway:
    def __init__(self, responses: list[dict[str, Any]] | None = None, *, default_ok: bool = True):
        self.responses = list(responses or [])
        self.default_ok = default_ok
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def create_decision(self, payload: dict[str, Any], *, max_attempts: int = 6) -> dict[str, Any]:
        with self._lock:
            self.calls.append({"payload": payload, "max_attempts": max_attempts})
            if self.responses:
                return self.responses.pop(0)
        if self.default_ok:
            return {"api_ok": True, "http_status": 200, "response": {"answers": {"ok": True}}, "latency_ms": 10.0}
        return {"api_ok": False, "http_status": 429, "response": {"error": "rate_limit"}, "latency_ms": 5.0}

    def health_probe(self) -> dict[str, Any]:
        return {"ok": self.default_ok, "http_status": 200 if self.default_ok else 429}


def test_pool_prioritizes_free_spills_on_429_and_recovers_after_cooldown():
    clock = _FakeClock(1000.0)
    primary = _StubGateway(
        responses=[
            {"api_ok": True, "http_status": 200, "response": {"answers": {"a": 1}}},
            {"api_ok": False, "http_status": 429, "response": {"error": "RESOURCE_EXHAUSTED"}},
            {"api_ok": True, "http_status": 200, "response": {"answers": {"a": 4}}},
        ]
    )
    fallback = _StubGateway(default_ok=True)
    pool = DecisionKeyPoolGateway(
        primary,
        fallback,
        cooldown_s_fn=lambda: 45.0,
        clock=clock,
    )

    # Call 1: served by free primary with max_attempts=1
    r1 = pool.create_decision({"id": 1})
    assert r1["api_ok"] is True
    assert r1["key_tier"] == "primary_free"
    assert primary.calls[0]["max_attempts"] == 1
    assert len(fallback.calls) == 0

    # Call 2: primary returns 429 -> immediately spills over to paid fallback with zero wait
    r2 = pool.create_decision({"id": 2})
    assert r2["api_ok"] is True
    assert r2["key_tier"] == "fallback_paid_spillover"
    assert len(primary.calls) == 2
    assert len(fallback.calls) == 1

    # Call 3 (within cooldown): bypasses primary completely, goes straight to paid fallback
    clock.advance(20.0)
    r3 = pool.create_decision({"id": 3})
    assert r3["api_ok"] is True
    assert r3["key_tier"] == "fallback_paid_cooldown"
    assert len(primary.calls) == 2
    assert len(fallback.calls) == 2

    # Call 4 (after cooldown expires): automatically probes free primary again and succeeds
    clock.advance(30.0)
    r4 = pool.create_decision({"id": 4})
    assert r4["api_ok"] is True
    assert r4["key_tier"] == "primary_free"
    assert len(primary.calls) == 3
    assert len(fallback.calls) == 2

    st = pool.stats()
    assert st["primary_ok"] == 2
    assert st["primary_429"] == 1
    assert st["spillovers"] == 1
    assert st["fallback_direct"] == 1
    assert st["fallback_ok"] == 2
    assert st["cooldown_remaining_s"] == 0.0


def test_pool_does_not_spill_on_400_bad_request():
    clock = _FakeClock(200.0)
    primary = _StubGateway(responses=[{"api_ok": False, "http_status": 400, "response": {"error": "bad_req"}}])
    fallback = _StubGateway(default_ok=True)
    pool = DecisionKeyPoolGateway(primary, fallback, cooldown_s_fn=lambda: 30.0, clock=clock)

    res = pool.create_decision({"bad": True})
    assert res["api_ok"] is False
    assert res["http_status"] == 400
    assert len(fallback.calls) == 0
    assert pool.stats()["cooldown_remaining_s"] == 0.0


def test_pool_thread_safety_under_concurrent_spillover():
    clock = _FakeClock(500.0)
    primary = _StubGateway(default_ok=False)  # always 429
    fallback = _StubGateway(default_ok=True)
    pool = DecisionKeyPoolGateway(primary, fallback, cooldown_s_fn=lambda: 40.0, clock=clock)

    results: list[dict[str, Any]] = []
    lock = threading.Lock()

    def _worker(i: int) -> None:
        r = pool.create_decision({"i": i})
        with lock:
            results.append(r)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 16
    assert all(r["api_ok"] for r in results)
    st = pool.stats()
    assert st["fallback_ok"] == 16
    assert st["primary_429"] >= 1
    assert st["cooldown_remaining_s"] == 40.0
