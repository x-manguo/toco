"""SQLite WAL persistence for unified folder-tree RunRecords, TaskStates, and ModelCalls."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any
import uuid

from toco.core.types import TaskState, TocoValidationError


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_local_hms(iso_ts: str | None) -> str | None:
    if not iso_ts:
        return None
    try:
        dt = datetime.fromisoformat(iso_ts).astimezone()
        return dt.strftime("%H:%M:%S.%f")[:-3]
    except Exception:
        return iso_ts


def _compute_gap_ms(prev_ended_at: str | None, cur_started_at: str | None) -> float | None:
    if not prev_ended_at or not cur_started_at:
        return None
    try:
        t0 = datetime.fromisoformat(prev_ended_at)
        t1 = datetime.fromisoformat(cur_started_at)
        return round(max(0.0, (t1 - t0).total_seconds() * 1000.0), 1)
    except Exception:
        return None


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    root_run_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    started_at TEXT NOT NULL,
    ended_at TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS run_records (
    run_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    parent_id TEXT,
    seq INTEGER NOT NULL DEFAULT 1,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    started_at TEXT NOT NULL,
    ended_at TEXT,
    duration_ms REAL NOT NULL DEFAULT 0.0,
    summary TEXT NOT NULL DEFAULT '',
    child_count INTEGER NOT NULL DEFAULT 0,
    input_json TEXT NOT NULL DEFAULT '{}',
    output_json TEXT NOT NULL DEFAULT '{}',
    artifacts_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE,
    FOREIGN KEY (parent_id) REFERENCES run_records(run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_run_records_parent ON run_records(parent_id, seq);
CREATE INDEX IF NOT EXISTS idx_run_records_session ON run_records(session_id, started_at);

CREATE TABLE IF NOT EXISTS task_states (
    session_id TEXT PRIMARY KEY,
    goal TEXT NOT NULL DEFAULT '',
    notes_json TEXT NOT NULL DEFAULT '[]',
    plan_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active',
    updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS model_calls (
    call_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    run_id TEXT,
    model TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    api_ok INTEGER NOT NULL DEFAULT 1,
    http_status INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_model_calls_session ON model_calls(session_id);

CREATE TABLE IF NOT EXISTS subtask_states (
    scope_key TEXT PRIMARY KEY,
    state_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
"""


class RunStore:
    """Thread-safe SQLite WAL store backing folder-style progressive RunRecord trees."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def create_session(self, title: str = "", metadata: dict[str, Any] | None = None) -> tuple[str, str]:
        """Create a new session and its root RunRecord; returns (session_id, root_run_id)."""
        session_id = _new_id("sess")
        root_run_id = _new_id("run")
        now = _utc_now()
        meta_str = json.dumps(metadata or {}, ensure_ascii=False)
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO sessions (session_id, root_run_id, title, status, started_at, metadata_json)
                    VALUES (?, ?, ?, 'active', ?, ?)
                    """,
                    (session_id, root_run_id, title, now, meta_str),
                )
                self._conn.execute(
                    """
                    INSERT INTO run_records (
                        run_id, session_id, parent_id, seq, kind, name, status,
                        started_at, summary, input_json
                    )
                    VALUES (?, ?, NULL, 1, 'session', ?, 'running', ?, ?, ?)
                    """,
                    (root_run_id, session_id, title or "session", now, title or "Active session", meta_str),
                )
                self._conn.execute(
                    """
                    INSERT INTO task_states (session_id, goal, notes_json, plan_json, status, updated_at)
                    VALUES (?, ?, '[]', '[]', 'active', ?)
                    """,
                    (session_id, title, now),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return session_id, root_run_id

    def close_session(self, session_id: str, *, status: str = "completed") -> None:
        """Mark an active session and its root RunRecord as ended."""
        now = _utc_now()
        with self._lock:
            try:
                self._conn.execute(
                    """
                    UPDATE sessions
                    SET status = ?, ended_at = COALESCE(ended_at, ?)
                    WHERE session_id = ?
                    """,
                    (status, now, session_id),
                )
                self._conn.execute(
                    """
                    UPDATE run_records
                    SET status = CASE WHEN status = 'running' THEN ? ELSE status END,
                        ended_at = COALESCE(ended_at, ?)
                    WHERE session_id = ? AND parent_id IS NULL
                    """,
                    ("ok" if status == "completed" else status, now, session_id),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def get_latest_session(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def start_run(
        self,
        *,
        session_id: str,
        parent_id: str | None,
        kind: str,
        name: str,
        input_data: dict[str, Any] | None = None,
        summary: str = "",
    ) -> str:
        """Create a new RunRecord node and atomically bump parent's child_count."""
        run_id = _new_id("run")
        now = _utc_now()
        input_str = json.dumps(input_data or {}, ensure_ascii=False, default=str)
        with self._lock:
            try:
                if parent_id is not None:
                    row = self._conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM run_records WHERE parent_id = ?",
                        (parent_id,),
                    ).fetchone()
                    seq = int(row["max_seq"]) + 1
                    self._conn.execute(
                        "UPDATE run_records SET child_count = child_count + 1 WHERE run_id = ?",
                        (parent_id,),
                    )
                else:
                    seq = 1
                self._conn.execute(
                    """
                    INSERT INTO run_records (
                        run_id, session_id, parent_id, seq, kind, name, status,
                        started_at, summary, input_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?)
                    """,
                    (run_id, session_id, parent_id, seq, kind, name, now, summary, input_str),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return run_id

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        duration_ms: float,
        summary: str,
        output_data: dict[str, Any] | None = None,
        artifacts: dict[str, Any] | None = None,
    ) -> None:
        now = _utc_now()
        out_str = json.dumps(output_data or {}, ensure_ascii=False, default=str)
        art_str = json.dumps(artifacts or {}, ensure_ascii=False, default=str)
        with self._lock:
            try:
                self._conn.execute(
                    """
                    UPDATE run_records
                    SET status = ?, ended_at = ?, duration_ms = ?, summary = ?,
                        output_json = ?, artifacts_json = ?
                    WHERE run_id = ?
                    """,
                    (status, now, round(float(duration_ms), 2), summary, out_str, art_str, run_id),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def record_model_call(
        self,
        *,
        session_id: str,
        run_id: str | None,
        model: str,
        endpoint: str,
        input_tokens: int,
        output_tokens: int,
        latency_ms: float,
        cost_usd: float,
        api_ok: bool,
        http_status: int | None = None,
    ) -> str:
        call_id = _new_id("mc")
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO model_calls (
                        call_id, session_id, run_id, model, endpoint,
                        input_tokens, output_tokens, latency_ms, cost_usd,
                        api_ok, http_status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        call_id,
                        session_id,
                        run_id,
                        model,
                        endpoint,
                        int(input_tokens),
                        int(output_tokens),
                        round(float(latency_ms), 2),
                        float(cost_usd),
                        1 if api_ok else 0,
                        http_status,
                        _utc_now(),
                    ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return call_id

    def get_session_totals(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            mc = self._conn.execute(
                """
                SELECT COUNT(*) AS calls,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                       COALESCE(SUM(latency_ms), 0.0) AS model_latency_ms
                FROM model_calls
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
            tools = self._conn.execute(
                """
                SELECT COUNT(*) AS tool_calls
                FROM run_records
                WHERE session_id = ? AND kind = 'tool'
                """,
                (session_id,),
            ).fetchone()
        return {
            "tool_calls": int(tools["tool_calls"]),
            "model_calls": int(mc["calls"]),
            "input_tokens": int(mc["input_tokens"]),
            "output_tokens": int(mc["output_tokens"]),
            "cost_usd": round(float(mc["cost_usd"]), 6),
            "model_latency_ms": round(float(mc["model_latency_ms"]), 2),
        }

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM run_records WHERE run_id = ?", (run_id,)).fetchone()
        return self._row_to_run(row) if row else None

    def inspect_run(
        self,
        run_id: str | None = None,
        *,
        mode: str = "children",
        only_abnormal: bool = False,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Folder-style progressive drill-down over RunRecords.

        - mode="children": returns node summary + lightweight direct children list (ls).
        - mode="detail": returns full input/output/artifacts JSON for this single node (cat).
        """
        if mode not in ("children", "detail"):
            raise TocoValidationError(f"Unsupported inspect_run mode: {mode!r} (expected 'children' or 'detail')")

        target_id = run_id
        if not target_id or target_id == "latest":
            latest = self.get_latest_session()
            if latest is None:
                raise TocoValidationError("No sessions found in database")
            target_id = latest["root_run_id"]

        node = self.get_run(target_id)
        if node is None:
            raise TocoValidationError(f"RunRecord not found: {target_id!r}")

        header = {
            "run_id": node["run_id"],
            "session_id": node["session_id"],
            "parent_id": node["parent_id"],
            "seq": node["seq"],
            "kind": node["kind"],
            "name": node["name"],
            "status": node["status"],
            "started_at": node["started_at"],
            "ended_at": node["ended_at"],
            "started_local": _to_local_hms(node["started_at"]),
            "ended_local": _to_local_hms(node["ended_at"]),
            "duration_ms": node["duration_ms"],
            "summary": node["summary"],
            "child_count": node["child_count"],
        }

        if mode == "detail":
            return {
                "mode": "detail",
                "node": header,
                "input": node["input"],
                "output": node["output"],
                "artifacts": node["artifacts"],
            }

        with self._lock:
            if only_abnormal:
                rows = self._conn.execute(
                    """
                    SELECT run_id, seq, kind, name, status, duration_ms, summary, child_count, started_at, ended_at
                    FROM run_records
                    WHERE parent_id = ? AND status != 'ok'
                    ORDER BY seq ASC
                    """,
                    (target_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT run_id, seq, kind, name, status, duration_ms, summary, child_count, started_at, ended_at
                    FROM run_records
                    WHERE parent_id = ?
                    ORDER BY seq ASC
                    """,
                    (target_id,),
                ).fetchall()

        children: list[dict[str, Any]] = []
        prev_end: str | None = None
        for r in rows:
            item = dict(r)
            item["started_local"] = _to_local_hms(item.get("started_at"))
            item["ended_local"] = _to_local_hms(item.get("ended_at"))
            item["gap_since_prev_ms"] = _compute_gap_ms(prev_end, item.get("started_at"))
            prev_end = item.get("ended_at") or item.get("started_at")
            children.append(item)
        total_children = len(children)
        truncated_earlier = 0
        if limit is not None and limit > 0 and total_children > limit:
            truncated_earlier = total_children - limit
            children = children[-limit:]
        return {
            "mode": "children",
            "only_abnormal": only_abnormal,
            "node": header,
            "total_children": total_children,
            "truncated_earlier": truncated_earlier,
            "children": children,
        }

    def list_session_runs(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM run_records WHERE session_id = ? ORDER BY started_at ASC, seq ASC",
                (session_id,),
            ).fetchall()
        return [self._row_to_run(r) for r in rows]

    def get_task_state(self, session_id: str) -> TaskState:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM task_states WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            return TaskState(session_id=session_id)
        return TaskState(
            session_id=row["session_id"],
            goal=row["goal"],
            notes=json.loads(row["notes_json"]),
            plan=json.loads(row["plan_json"]),
            status=row["status"],
            updated_at=row["updated_at"],
        )

    def save_task_state(self, state: TaskState) -> TaskState:
        state.updated_at = _utc_now()
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO task_states (session_id, goal, notes_json, plan_json, status, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        goal = excluded.goal,
                        notes_json = excluded.notes_json,
                        plan_json = excluded.plan_json,
                        status = excluded.status,
                        updated_at = excluded.updated_at
                    """,
                    (
                        state.session_id,
                        state.goal,
                        json.dumps(state.notes, ensure_ascii=False),
                        json.dumps(state.plan, ensure_ascii=False),
                        state.status,
                        state.updated_at,
                    ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return state

    def get_subtask_state(self, scope_key: str = "active") -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT state_json FROM subtask_states WHERE scope_key = ?",
                (scope_key,),
            ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row["state_json"])
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def save_subtask_state(self, state_dict: dict[str, Any], *, scope_key: str = "active") -> None:
        now = _utc_now()
        payload = json.dumps(state_dict, ensure_ascii=False)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO subtask_states (scope_key, state_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(scope_key) DO UPDATE SET
                        state_json = excluded.state_json,
                        updated_at = excluded.updated_at
                    """,
                    (scope_key, payload, now),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def update_subtask_state(
        self,
        updater: Any,
        *,
        scope_key: str = "active",
    ) -> dict[str, Any]:
        """Atomically read-modify-write `subtask_states` inside a `BEGIN IMMEDIATE` transaction."""
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT state_json FROM subtask_states WHERE scope_key = ?",
                    (scope_key,),
                ).fetchone()
                current: dict[str, Any] | None = None
                if row:
                    try:
                        parsed = json.loads(row["state_json"])
                        if isinstance(parsed, dict):
                            current = parsed
                    except Exception:
                        current = None
                updated = updater(current)
                if not isinstance(updated, dict):
                    raise ValueError("update_subtask_state updater must return a dict")
                payload = json.dumps(updated, ensure_ascii=False)
                self._conn.execute(
                    """
                    INSERT INTO subtask_states (scope_key, state_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(scope_key) DO UPDATE SET
                        state_json = excluded.state_json,
                        updated_at = excluded.updated_at
                    """,
                    (scope_key, payload, now),
                )
                self._conn.commit()
                return updated
            except Exception:
                self._conn.rollback()
                raise

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "run_id": row["run_id"],
            "session_id": row["session_id"],
            "parent_id": row["parent_id"],
            "seq": int(row["seq"]),
            "kind": row["kind"],
            "name": row["name"],
            "status": row["status"],
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "duration_ms": float(row["duration_ms"]),
            "summary": row["summary"],
            "child_count": int(row["child_count"]),
            "input": json.loads(row["input_json"]),
            "output": json.loads(row["output_json"]),
            "artifacts": json.loads(row["artifacts_json"]),
        }
