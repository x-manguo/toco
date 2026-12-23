"""Unit tests for out-of-process Antigravity subagent transcript brief extractor."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from toco.tools.transcript_brief import (
    estimate_tokens,
    parse_transcript_brief,
    render_markdown,
)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def test_strips_thinking_folds_noise_and_extracts_mcp_and_errors(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    cid = "aaaaaaaa-1111-2222-3333-444444444444"
    parent_cid = "99999999-aaaa-bbbb-cccc-dddddddddddd"
    tpath = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
    full_path = brain / cid / ".system_generated" / "logs" / "transcript_full.jsonl"

    secret_thought = "PRIVATE_CHAIN_OF_THOUGHT_DO_NOT_LEAK_98765"
    compact_rows = [
        {
            "step_index": 0,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": "2026-12-16T01:00:00Z",
            "content": f"[Message] timestamp=2026-12-16T01:00:00Z sender={parent_cid} content=Open Settings and check battery.",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-16T01:00:01Z",
            "model": "gemini-3.5-flash-lite",
            "input_tokens": 1200,
            "cache_read_tokens": 4800,
            "output_tokens": 150,
            "thinking": secret_thought,
            "tool_calls": [
                {"name": "read_file", "args": {"Path": '"/home/u/.gemini/antigravity/mcp/toco/tap.json"'}},
                {"name": "call_mcp_tool", "args": {"ServerName": '"toco_toco-mobile"', "ToolName": '"tap"', "Arguments": '{"visual_appearance":"设置图标","intent":"打开设置"}'}},
            ],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-16T01:00:02Z",
            "content": "Created At: x\nCompleted At: y\n{\"name\":\"tap\"}",
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-16T01:00:04Z",
            "content": (
                "Created At: x\nCompleted At: y\n"
                '{"ok": true, "status": "ok", "run_id": "run_abc123", "summary": "已点击 设置图标，画面已变化", '
                '"data": {"media_id": "after_tap_001"}}'
            ),
        },
        {
            "step_index": 4,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-16T01:00:05Z",
            "model": "gemini-3.5-flash-lite",
            "input_tokens": 500,
            "cache_read_tokens": 5500,
            "output_tokens": 80,
            "thinking": secret_thought + "_2",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": '"/tmp/after_tap_001.png"'}},
                {"name": "run_command", "args": {"CommandLine": '"pytest tests/test_x.py"', "toolSummary": '"Run unit tests"'}},
            ],
        },
        {
            "step_index": 5,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-16T01:00:06Z",
            "content": "Showing binary file of type image/png",
            "media": [{"mime_type": "image/png", "uri": "file:///tmp/after_tap_001.png"}],
        },
        {
            "step_index": 6,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "exit_code": 1,
            "created_at": "2026-12-16T01:00:09Z",
            "content": "Command exited with code 1.\n\nCommand output:\n2 failed, 10 passed in 1.2s\nAssertionError: boom",
        },
        {
            "step_index": 7,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-16T01:00:10Z",
            "model": "gemini-3.5-flash-lite",
            "input_tokens": 300,
            "cache_read_tokens": 6000,
            "output_tokens": 60,
            "tool_calls": [
                {"name": "call_mcp_tool", "args": {"ServerName": '"toco_toco-mobile"', "ToolName": '"subtask_control"', "Arguments": '{"action":"report"}'}},
            ],
        },
        {
            "step_index": 8,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-16T01:00:11Z",
            "content": 'Created At: x\n{"ok": true, "status": "checkpoint", "summary": "到达巡检点", "data": {"supervision": {"trun...',
            "truncated_fields": ["content"],
        },
        {
            "step_index": 9,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-16T01:00:12Z",
            "model": "gemini-3.5-flash-lite",
            "input_tokens": 200,
            "cache_read_tokens": 6100,
            "output_tokens": 40,
            "content": "已按巡检暂停并汇报给上层。",
        },
    ]

    full_rows = [dict(r) for r in compact_rows]
    full_rows[8] = dict(compact_rows[8])
    full_rows[8]["content"] = (
        "Created At: x\n"
        + json.dumps(
            {
                "ok": True,
                "status": "checkpoint",
                "summary": "到达巡检点",
                "data": {
                    "supervision": {
                        "trigger": "checkpoint_every_9",
                        "collage_media_id": "collage_9grid_01",
                        "latest_media_id": "after_tap_001",
                    }
                },
            },
            ensure_ascii=False,
        )
    )
    del full_rows[8]["truncated_fields"]

    _write_jsonl(tpath, compact_rows)
    _write_jsonl(full_path, full_rows)

    brief = parse_transcript_brief(tpath)
    md = render_markdown(brief)

    assert brief.is_subagent is True
    assert brief.parent_conversation_id == parent_cid
    assert brief.stripped_thinking_entries == 2
    assert brief.schema_reads_collapsed == 1
    assert brief.screenshot_views_merged == 1
    assert "collage_9grid_01" in brief.collage_media_ids
    assert brief.latest_media_id == "after_tap_001"
    assert len(brief.errors) == 2  # pytest exit=1 + checkpoint alert
    assert any("2 failed, 10 passed" in t for t in brief.test_results)
    assert secret_thought not in md
    assert "mcp:tap" in md
    # Success step with `intent` keeps crisp intent and hides verbose visual_appearance
    assert "mcp:tap`(打开设置)" in md
    assert "设置图标" not in md
    assert "👁" in md
    assert "collage_9grid_01" in md
    assert estimate_tokens(md) < 500


def test_failed_mcp_step_expands_visual_appearance_and_no_omission_under_60(tmp_path: Path) -> None:
    tpath = tmp_path / "transcript.jsonl"
    rows: list[dict] = [
        {"step_index": 0, "type": "SYSTEM_MESSAGE", "created_at": "2026-12-16T01:00:00Z", "content": "sender=11111111-1111-1111-1111-111111111111 content=Test"},
    ]
    step = 1
    # 12 successful taps with intent + 1 failed tap with intent & visual_appearance
    for idx in range(12):
        rows.append(
            {
                "step_index": step,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-16T01:00:01Z",
                "model": "gemini-3.5-flash-lite",
                "tool_calls": [
                    {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": '"toco_toco-mobile"',
                            "ToolName": '"tap"',
                            "Arguments": json.dumps(
                                {"intent": f"点击第{idx+1}项", "visual_appearance": f"超长按钮外观描述_{idx+1}"},
                                ensure_ascii=False,
                            ),
                        },
                    }
                ],
            }
        )
        rows.append(
            {
                "step_index": step + 1,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-16T01:00:02Z",
                "content": json.dumps({"ok": True, "status": "ok", "summary": "已点击 norm=[500,500]，画面已变化"}, ensure_ascii=False),
            }
        )
        step += 2

    rows.append(
        {
            "step_index": step,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-16T01:00:03Z",
            "model": "gemini-3.5-flash-lite",
            "tool_calls": [
                {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": '"toco_toco-mobile"',
                        "ToolName": '"tap"',
                        "Arguments": json.dumps(
                            {"intent": "点击提交按钮", "visual_appearance": "右下角绿色圆角胶囊「提交」"},
                            ensure_ascii=False,
                        ),
                    },
                }
            ],
        }
    )
    rows.append(
        {
            "step_index": step + 1,
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-16T01:00:04Z",
            "content": json.dumps(
                {"ok": False, "status": "not_found", "error_code": "target_verification_failed", "summary": "score=0.31 < 0.65"},
                ensure_ascii=False,
            ),
        }
    )
    _write_jsonl(tpath, rows)

    brief = parse_transcript_brief(tpath)
    md = render_markdown(brief)
    assert "omitted" not in md
    assert len(brief.actions) == 13
    # Success steps hide visual_appearance
    assert "超长按钮外观描述_1" not in md
    assert "点击第12项" in md
    # Failed step expands visual_appearance alongside intent
    assert "点击提交按钮 | 右下角绿色圆角胶囊「提交」" in md


def test_mcp_server_inspect_subagent_brief_tool(tmp_path: Path) -> None:
    import asyncio
    from mcp import types as mcp_types
    from tests.test_tools_e2e import AlwaysCenterDecisionClient, FakeDeviceDriver
    from toco.config import TocoSettings
    from toco.hosts.mcp_server import build_mcp_server
    from toco.runtime.controller import TocoRuntime

    brain = tmp_path / "brain"
    cid = "deadbeef-0000-1111-2222-333333333333"
    tpath = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(
        tpath,
        [
            {"step_index": 0, "type": "SYSTEM_MESSAGE", "created_at": "2026-12-16T01:00:00Z", "content": "sender=aaaaaaaa-0000-1111-2222-333333333333 content=Demo"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-16T01:00:01Z",
                "model": "gemini-3.5-flash-lite",
                "thinking": "TOP_SECRET_THOUGHT_XYZ",
                "content": "当前状态：已完成。\n下一步计划：待验收。\n卡点：无。",
            },
        ],
    )

    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings=settings,
        driver=FakeDeviceDriver(),
        decision_client=AlwaysCenterDecisionClient(),
        session_title="brief_test",
    )
    server = build_mcp_server(rt)

    async def _run() -> dict:
        tools = await server.list_tools()
        assert "inspect_subagent_brief" in {t.name for t in tools}
        res = await server.call_tool(
            "inspect_subagent_brief",
            {"conversation_id": "deadbeef", "brain_root": str(brain)},
        )
        blocks = list(res.content)
        assert not any(isinstance(b, mcp_types.ImageContent) for b in blocks)
        return json.loads(blocks[0].text)

    payload = asyncio.run(_run())
    assert payload["ok"] is True
    assert payload["tool"] == "inspect_subagent_brief"
    assert payload["data"]["conversation_id"] == cid
    assert payload["data"]["next_since_step"] == 2
    assert "TOP_SECRET_THOUGHT_XYZ" not in payload["data"]["brief_markdown"]
    assert "当前状态：已完成" in payload["data"]["brief_markdown"]


def test_v53_mcp_tools_formatting_in_transcript_brief(tmp_path: Path) -> None:
    tpath = tmp_path / "v53_transcript.jsonl"
    rows = [
        {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-20T01:00:00Z", "content": "查设置电池电量"},
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-20T01:00:01Z",
            "model": "flash",
            "tool_calls": [
                {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "toco_toco-mobile",
                        "ToolName": "query_roadbook",
                        "Arguments": {"app": "android_settings", "goal": "电池"},
                    },
                },
                {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "toco_toco-mobile",
                        "ToolName": "run_script",
                        "Arguments": {"summary": "打开设置查电池", "profile": "operator", "code": 'macros.open_app("设置")'},
                    },
                },
            ],
        },
        {"step_index": 2, "type": "GENERIC", "status": "DONE", "content": '{"ok": true, "status": "ok", "summary": "命中 android_settings"}'},
        {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": '{"ok": true, "status": "ok", "run_id": "run_v53", "summary": "脚本成功 (2步)"}'},
    ]
    tpath.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    brief = parse_transcript_brief(tpath)
    assert any(a.tool == "mcp:query_roadbook" and "android_settings" in a.arg_summary for a in brief.actions)
    assert any(a.tool == "mcp:run_script" and "打开设置查电池" in a.arg_summary for a in brief.actions)


def test_since_step_incremental_filter(tmp_path: Path) -> None:
    tpath = tmp_path / "transcript.jsonl"
    rows = [
        {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-16T01:00:00Z", "content": "Hello"},
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-16T01:00:01Z",
            "model": "m1",
            "tool_calls": [{"name": "read_file", "args": {"Path": '"/a/old.py"'}}],
        },
        {"step_index": 2, "type": "GENERIC", "status": "DONE", "created_at": "2026-12-16T01:00:02Z", "content": "ok"},
        {
            "step_index": 10,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-16T01:00:10Z",
            "model": "m1",
            "tool_calls": [{"name": "edit_file", "args": {"Path": '"/a/new.py"'}}],
        },
        {"step_index": 11, "type": "GENERIC", "status": "DONE", "created_at": "2026-12-16T01:00:11Z", "content": "ok"},
    ]
    _write_jsonl(tpath, rows)

    brief = parse_transcript_brief(tpath, since_step=10)
    assert brief.is_subagent is False
    assert [a.tool for a in brief.actions] == ["edit_file"]
    assert brief.modified_files == ["new.py"]


def test_stop_hook_writes_only_for_subagent_and_mirrors_to_parent(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    parent_cid = "11111111-2222-3333-4444-555555555555"
    sub_cid = "22222222-3333-4444-5555-666666666666"
    (brain / parent_cid).mkdir(parents=True)

    sub_tpath = brain / sub_cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(
        sub_tpath,
        [
            {
                "step_index": 0,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-16T02:00:00Z",
                "content": f"[Message] timestamp=2026-12-16T02:00:00Z sender={parent_cid} content=Do X",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-16T02:00:02Z",
                "model": "gemini-3.5-flash-lite",
                "thinking": "SHOULD_NEVER_APPEAR",
                "content": "Done X.",
            },
        ],
    )

    script = Path(__file__).resolve().parents[1] / "scripts" / "subagent_brief.py"
    hook_in = json.dumps(
        {
            "conversationId": sub_cid,
            "transcriptPath": str(sub_tpath),
            "artifactDirectoryPath": str(brain / sub_cid),
            "terminationReason": "NO_TOOL_CALL",
            "hookEventName": "Stop",
        }
    )
    proc = subprocess.run(
        [sys.executable, str(script), "--hook-stop", "--brain-root", str(brain)],
        input=hook_in,
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(proc.stdout.strip()) == {}

    own_brief = brain / sub_cid / "scratch" / "subagent_brief.md"
    parent_mirror = brain / parent_cid / "scratch" / "subagent_briefs" / f"{sub_cid[:8]}.md"
    assert own_brief.is_file()
    assert parent_mirror.is_file()
    content = own_brief.read_text(encoding="utf-8")
    assert "SHOULD_NEVER_APPEAR" not in content
    assert "Done X." in content

    # Main conversation must NOT write a subagent brief
    main_cid = "33333333-4444-5555-6666-777777777777"
    main_tpath = brain / main_cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(
        main_tpath,
        [{"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-16T02:00:00Z", "content": "Hi"}],
    )
    main_in = json.dumps(
        {
            "conversationId": main_cid,
            "transcriptPath": str(main_tpath),
            "artifactDirectoryPath": str(brain / main_cid),
            "terminationReason": "NO_TOOL_CALL",
            "hookEventName": "Stop",
        }
    )
    proc2 = subprocess.run(
        [sys.executable, str(script), "--hook-stop", "--brain-root", str(brain)],
        input=main_in,
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(proc2.stdout.strip()) == {}
    assert not (brain / main_cid / "scratch" / "subagent_brief.md").exists()
