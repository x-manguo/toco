"""Scoped hierarchical RunRecord recorder for tools, locators, and model calls."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import threading
import time
from typing import Any, Iterator

from toco.storage.db import RunStore


@dataclass
class ActiveRunScope:
    run_id: str
    status: str = "ok"
    summary: str = ""
    output: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[str, Any] = field(default_factory=dict)


class RunRecorder:
    """Tracks parent/child RunRecord hierarchy automatically across nested calls."""

    def __init__(self, store: RunStore, session_id: str, root_run_id: str):
        self.store = store
        self.session_id = session_id
        self.root_run_id = root_run_id
        self._local = threading.local()

    def _stack(self) -> list[str]:
        st = getattr(self._local, "stack", None)
        if st is None:
            st = [self.root_run_id]
            self._local.stack = st
        return st

    @property
    def current_parent_id(self) -> str:
        return self._stack()[-1]

    @contextmanager
    def span(
        self,
        *,
        kind: str,
        name: str,
        input_data: dict[str, Any] | None = None,
        summary: str = "",
    ) -> Iterator[ActiveRunScope]:
        stack = self._stack()
        parent_id = stack[-1]
        run_id = self.store.start_run(
            session_id=self.session_id,
            parent_id=parent_id,
            kind=kind,
            name=name,
            input_data=input_data,
            summary=summary,
        )
        scope = ActiveRunScope(run_id=run_id, summary=summary)
        stack.append(run_id)
        t0 = time.perf_counter()
        try:
            yield scope
        except Exception as exc:
            scope.status = "error"
            scope.summary = scope.summary or f"{type(exc).__name__}: {exc}"
            scope.output.setdefault("error", f"{type(exc).__name__}: {exc}")
            raise
        finally:
            stack.pop()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.store.finish_run(
                run_id,
                status=scope.status,
                duration_ms=elapsed_ms,
                summary=scope.summary or f"{name} ({scope.status})",
                output_data=scope.output,
                artifacts=scope.artifacts,
            )

    def record_model_call(
        self,
        *,
        model: str,
        endpoint: str,
        input_tokens: int,
        output_tokens: int,
        latency_ms: float,
        cost_usd: float,
        api_ok: bool,
        http_status: int | None = None,
    ) -> str:
        return self.store.record_model_call(
            session_id=self.session_id,
            run_id=self.current_parent_id,
            model=model,
            endpoint=endpoint,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            cost_usd=cost_usd,
            api_ok=api_ok,
            http_status=http_status,
        )
