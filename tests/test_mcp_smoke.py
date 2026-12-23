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
            "locate",
            "crop_zoom",
            "touch_down",
            "touch_move",
            "move_until",
            "touch_up",
            "need_human",
            "inspect_run",
            "view_image",
            "build_collage",
            "read_roadbook",
            "write_roadbook",
            "note",
        }
        assert expected.issubset(names)

        # Call observe -> CallToolResult(content=[TextContent(envelope JSON), ImageContent(jpeg)])
        obs_res = await server.call_tool("observe", {})
        blocks = list(obs_res.content)
        assert any(isinstance(b, mcp_types.TextContent) for b in blocks)
        assert any(isinstance(b, mcp_types.ImageContent) for b in blocks)
        text_block = next(b for b in blocks if isinstance(b, mcp_types.TextContent))
        env = json.loads(text_block.text)
        assert env["ok"] is True and env["tool"] == "observe"

        # Call tap via coord
        tap_res = await server.call_tool("tap", {"x": 500, "y": 500, "wait_after_s": 0.0})
        tap_blocks = list(tap_res.content)
        tap_env = json.loads(next(b for b in tap_blocks if isinstance(b, mcp_types.TextContent)).text)
        assert tap_env["ok"] is True and tap_env["data"]["locator_backend"] == "coord"

        # Call type_text with reserved method='typing'
        typing_res = await server.call_tool("type_text", {"text": "hello", "method": "typing", "wait_after_s": 0.0})
        typing_env = json.loads(next(b for b in list(typing_res.content) if isinstance(b, mcp_types.TextContent)).text)
        assert typing_env["ok"] is False and typing_env["status"] == "not_implemented"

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

                rb_res = await session.call_tool("read_roadbook", {"name": "android_common"})
                payload = json.loads(rb_res.content[0].text)
                assert payload["ok"] is True
                assert "A3" in payload["data"]["content"]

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
            "write_roadbook",
            {"name": "music_app", "content": "# Music\n- [按钮] 加入歌单 vs 加入播放队列", "tier": "local"},
        )
        w_env = json.loads(w_res.content[0].text)
        assert w_env["ok"] is True and w_env["data"]["tier"] == "local"

        r_res = await server.call_tool("read_roadbook", {"name": "music_app"})
        r_env = json.loads(r_res.content[0].text)
        assert r_env["ok"] is True and "加入歌单" in r_env["data"]["content"]

    try:
        asyncio.run(_run())
    finally:
        rt.close()

