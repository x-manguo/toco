"""Smoke tests verifying MCPServer tool registration and tool call content under mcp v2."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from mcp import types as mcp_types

from tests.test_tools_e2e import AlwaysCenterDecisionClient, FakeDeviceDriver
from toco.config import TocoSettings
from toco.hosts.mcp_server import build_mcp_server
from toco.runtime.controller import TocoRuntime


def test_mcp_server_tool_listing_and_invocation(tmp_path: Path):
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=FakeDeviceDriver(),
        decision_client=AlwaysCenterDecisionClient(),
        session_title="mcp_smoke",
    )
    server = build_mcp_server(rt)

    async def _run() -> None:
        tools = await server.list_tools()
        names = {t.name for t in tools}
        expected = {
            "doctor",
            "observe",
            "tap",
            "long_press",
            "swipe",
            "type_text",
            "press_key",
            "wait",
            "crop_zoom",
            "record_video",
            "run_python",
            "touch_down",
            "touch_move",
            "move_until",
            "touch_up",
            "run_script",
            "query_roadbook",
            "add_user_tip",
            "save_app_roadbook",
            "need_human",
            "inspect_run",
            "view_image",
            "subtask_control",
            "inspect_subagent_brief",
        }
        assert names == expected

        # Call observe -> CallToolResult(content=[TextContent(envelope JSON), ImageContent(jpeg)])
        obs_res = await server.call_tool("observe", {})
        blocks = list(obs_res.content)
        assert any(isinstance(b, mcp_types.TextContent) for b in blocks)
        assert any(isinstance(b, mcp_types.ImageContent) for b in blocks)
        text_block = next(b for b in blocks if isinstance(b, mcp_types.TextContent))
        env = json.loads(text_block.text)
        assert env["ok"] is True and env["tool"] == "observe"

        # Call tap via coord (including count=3 multi-tap)
        tap_res = await server.call_tool("tap", {"x": 500, "y": 500, "count": 3, "interval_ms": 10, "wait_after_s": 0.0})
        tap_blocks = list(tap_res.content)
        tap_env = json.loads(next(b for b in tap_blocks if isinstance(b, mcp_types.TextContent)).text)
        assert tap_env["ok"] is True and tap_env["data"]["locator_backend"] == "coord"
        assert tap_env["data"]["count"] == 3

        # Verify pure-touch type_text schema has no keyboard-dependent flags
        tt_tool = next(t for t in tools if t.name == "type_text")
        tt_schema = getattr(tt_tool, "input_schema", None) or getattr(tt_tool, "inputSchema", {})
        tt_props = set((tt_schema.get("properties") or {}).keys())
        assert not (tt_props & {"method", "clear_first", "clear", "press_enter", "intent"})

        # Call inspect_run -> returns TextContent only (no image bloat)
        ins_res = await server.call_tool("inspect_run", {"run_id": "latest", "mode": "children"})
        ins_blocks = list(ins_res.content)
        assert not any(isinstance(b, mcp_types.ImageContent) for b in ins_blocks)
        ins_env = json.loads(ins_blocks[0].text)
        assert ins_env["ok"] is True and len(ins_env["data"]["children"]) >= 2

    try:
        asyncio.run(_run())
    finally:
        rt.close()


def test_mcp_stdio_entrypoint_boot_and_tool_call(tmp_path: Path):
    """Spawn the real `toco-mcp` process over Stdio JSON-RPC to confirm clean stdout protocol."""
    import sys
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def _run_stdio() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "toco.hosts.mcp_server"],
            env={
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                "TOCO_DATA_DIR": str(tmp_path / "stdio_data"),
                "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
            },
        )
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools_res = await session.list_tools()
                names = {t.name for t in tools_res.tools}
                assert "observe" in names and "tap" in names and "inspect_run" in names
                assert len(names) == 24

                rb_res = await session.call_tool("query_roadbook", {})
                payload = json.loads(rb_res.content[0].text)
                assert payload["ok"] is True
                assert payload["tool"] == "query_roadbook"

    asyncio.run(_run_stdio())


def test_mcp_write_roadbook_isolated(tmp_path: Path):
    settings = TocoSettings(
        data_dir=tmp_path / "data",
        knowledge_base_dir=tmp_path / "kb",
        allow_sibling_dev_fallbacks=False,
    )
    rt = TocoRuntime(
        settings,
        driver=FakeDeviceDriver(),
        decision_client=AlwaysCenterDecisionClient(),
        session_title="mcp_rb",
    )
    server = build_mcp_server(rt)

    async def _run() -> None:
        w_res = await server.call_tool(
            "save_app_roadbook",
            {
                "slug": "music_app",
                "app_name": "音乐测试",
                "alias": "music",
                "index_body": "# 音乐测试\n- 首页：推荐流与底部导航",
                "pages": {
                    "player": "---\nid: player\ntitle: 播放页\nparent: index\n---\n- 按钮：加入歌单 vs 加入播放队列",
                },
            },
        )
        w_env = json.loads(w_res.content[0].text)
        assert w_env["ok"] is True and w_env["data"]["slug"] == "music_app"

        r_res = await server.call_tool("query_roadbook", {"app": "music_app", "pages": ["player"]})
        r_env = json.loads(r_res.content[0].text)
        assert r_env["ok"] is True
        assert "加入歌单" in json.dumps(r_env["data"], ensure_ascii=False)

    try:
        asyncio.run(_run())
    finally:
        rt.close()

