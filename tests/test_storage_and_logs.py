"""Tests for SQLite WAL RunStore folder-tree logs, MediaStore dedup/collage, and HTML report."""
from __future__ import annotations

from pathlib import Path
import sqlite3

from PIL import Image
import pytest

from toco.core.types import TocoValidationError
from toco.storage.db import RunStore
from toco.storage.html_report import export_session_html_report
from toco.storage.media import MediaStore, build_keyframe_collage


def test_run_store_wal_tree_and_progressive_inspect(tmp_path: Path):
    db_path = tmp_path / "toco.db"
    store = RunStore(db_path)

    # Confirm WAL journal mode is active
    with sqlite3.connect(str(db_path)) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"

    sess_id, root_id = store.create_session("demo_session")
    r1 = store.start_run(session_id=sess_id, parent_id=root_id, kind="tool", name="observe")
    store.finish_run(r1, status="ok", duration_ms=42.5, summary="Captured 1080x2400", output_data={"w": 1080})

    r2 = store.start_run(session_id=sess_id, parent_id=root_id, kind="tool", name="tap")
    r2a = store.start_run(session_id=sess_id, parent_id=r2, kind="substep", name="locate.vision")
    store.finish_run(r2a, status="not_found", duration_ms=110.0, summary="Target absent")
    store.finish_run(r2, status="not_found", duration_ms=120.0, summary="未定位到目标", artifacts={"screenshot_id": "img_1"})

    # Children view (ls)
    ls_all = store.inspect_run("latest", mode="children")
    assert ls_all["node"]["run_id"] == root_id
    assert ls_all["node"]["child_count"] == 2
    assert [c["name"] for c in ls_all["children"]] == ["observe", "tap"]
    # Timestamps and inter-step gap telemetry are attached cleanly
    assert ls_all["children"][0]["started_local"] is not None
    assert ls_all["children"][0]["ended_local"] is not None
    assert ls_all["children"][0]["gap_since_prev_ms"] is None
    assert ls_all["children"][1]["gap_since_prev_ms"] is not None and ls_all["children"][1]["gap_since_prev_ms"] >= 0.0
    # Children listing must NOT leak full raw payload dicts
    assert "input" not in ls_all["children"][0]

    # Abnormal filter
    ls_bad = store.inspect_run(root_id, mode="children", only_abnormal=True)
    assert [c["name"] for c in ls_bad["children"]] == ["tap"]

    # Detail view (cat)
    detail = store.inspect_run(r2, mode="detail")
    assert detail["node"]["child_count"] == 1
    assert detail["artifacts"]["screenshot_id"] == "img_1"
    store.close()


def test_media_store_dedup_collage_and_html_report(tmp_path: Path):
    store = RunStore(tmp_path / "toco.db")
    media = MediaStore(tmp_path / "media")

    im1 = Image.new("RGB", (360, 720), (40, 80, 160))
    im2 = Image.new("RGB", (360, 720), (180, 60, 60))

    id1, p1, sha1 = media.save_image(im1, tag="step")
    id1_dup, p1_dup, sha1_dup = media.save_image(im1, tag="step")
    assert id1 == id1_dup and p1 == p1_dup and sha1 == sha1_dup

    id2, _, _ = media.save_image(im2, tag="step")
    collage = build_keyframe_collage([(im1, "1. Home"), (im2, "2. Settings")], cols=2)
    assert collage.size[0] > 720 and collage.size[1] > 720

    b64, mime = media.encode_for_mcp(id1, max_edge=400, fmt="jpeg")
    assert mime == "image/jpeg" and len(b64) > 100

    with pytest.raises(TocoValidationError):
        media.get_path("../etc/passwd")

    sess_id, root_id = store.create_session("report_test")
    r1 = store.start_run(session_id=sess_id, parent_id=root_id, kind="tool", name="tap")
    store.finish_run(
        r1,
        status="ok",
        duration_ms=150.0,
        summary="OK",
        output_data={"timings_ms": {"before_capture_ms": 40.0, "locate_ms": 80.0, "driver_exec_ms": 30.0}},
        artifacts={"screenshot_id": id1},
    )

    html_path = export_session_html_report(store, media, tmp_path / "report.html", session_id=sess_id)
    text = html_path.read_text(encoding="utf-8")
    assert sess_id in text
    assert "data:image/jpeg;base64," in text
    assert id1 in text
    assert "locate_ms: 80.0ms" in text
    store.close()
