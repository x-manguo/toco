"""Regression tests for MCP 24-tool slimming, pure-touch tap/type_text, L2 backend guard, and prompt hygiene."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from PIL import Image

from tests.test_tools_e2e import AlwaysCenterDecisionClient, FakeDeviceDriver
from toco.config import TocoSettings
from toco.hosts.mcp_server import build_mcp_server
from toco.runtime.controller import TocoRuntime
from toco.tools.extract_items import decision_filter, distill, extract_items

REPO_ROOT = Path(__file__).resolve().parents[1]

EXPECTED_24_MCP_TOOLS = {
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

REMOVED_9_MCP_TOOLS = {
    "double_tap",
    "locate",
    "decide",
    "write_hot_roadbook",
    "run_plan",
    "build_collage",
    "read_roadbook",
    "write_roadbook",
    "note",
}


class _CountingDriver(FakeDeviceDriver):
    def __init__(self) -> None:
        super().__init__()
        self.tap_calls: list[tuple[int, int]] = []
        self.double_tap_calls: list[tuple[int, int, int]] = []

    def tap(self, x: int, y: int) -> None:
        self.tap_calls.append((x, y))
        super().tap(x, y)

    def double_tap(self, x: int, y: int, *, interval_ms: int = 80) -> None:
        self.double_tap_calls.append((x, y, interval_ms))
        self.tap_calls.append((x, y))
        self.tap_calls.append((x, y))


def test_mcp_24_tools_and_docstring_terminology_hygiene(tmp_path: Path):
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=_CountingDriver(),
        decision_client=AlwaysCenterDecisionClient(),
        session_title="mcp_hygiene",
    )
    server = build_mcp_server(rt)

    async def _check() -> None:
        tools = await server.list_tools()
        names = {t.name for t in tools}
        assert names == EXPECTED_24_MCP_TOOLS
        assert not (names & REMOVED_9_MCP_TOOLS)

        by_name = {t.name: t for t in tools}
        for name, tool in by_name.items():
            desc = (tool.description or "").strip()
            low = desc.lower()
            assert "decision-1" not in low, f"{name} still mentions Decision-1"
            assert "decision-2" not in low, f"{name} still mentions Decision-2"
            assert "gboard" not in low, f"{name} still mentions Gboard brand name"

        # No conflicting `intent` log param on single-step tools
        for single_step in ("tap", "long_press", "swipe", "type_text", "press_key", "wait"):
            schema = getattr(by_name[single_step], "input_schema", None) or getattr(by_name[single_step], "inputSchema", {})
            props = set((schema.get("properties") or {}).keys())
            assert "intent" not in props, f"{single_step} must not expose conflicting `intent` param"

        # Streaming touch lifecycle tags present
        assert "[1/3" in (by_name["touch_down"].description or "")
        assert "[2/3" in (by_name["touch_move"].description or "")
        assert "[2/3" in (by_name["move_until"].description or "")
        assert "[3/3" in (by_name["touch_up"].description or "")

    try:
        asyncio.run(_check())
    finally:
        rt.close()


def test_plugin_prompts_hygiene_and_no_hardcoded_macros():
    prompt_files = [
        REPO_ROOT / ".agents/plugins/toco/skills/toco-android/SKILL.md",
        REPO_ROOT / ".agents/plugins/toco/agents/toco-commander.md",
        REPO_ROOT / ".agents/plugins/toco/agents/toco-operator.md",
        REPO_ROOT / ".agents/plugins/toco/agents/toco-explorer.md",
    ]
    for p in prompt_files:
        text = p.read_text(encoding="utf-8")
        low = text.lower()
        assert "gboard" not in low, f"{p.name} still mentions Gboard"
        assert "decision-1" not in low, f"{p.name} still mentions Decision-1"
        assert "decision-2" not in low, f"{p.name} still mentions Decision-2"
        assert "clipboard_ctrl_v" not in low, f"{p.name} still mentions clipboard_ctrl_v"
        assert "macros.shopdemo" not in low, f"{p.name} still hardcodes app-specific macros"
        assert "macros.dealdemo" not in low, f"{p.name} still hardcodes app-specific macros"
        assert "macros.settings" not in low, f"{p.name} still hardcodes macros.settings"
        assert "3.5 flash-lite" not in low, f"{p.name} still hardcodes 3.5 Flash-Lite"
        assert "4-hydrogen" not in low, f"{p.name} still hardcodes 4-Hydrogen"


def test_tap_count_and_pure_touch_type_text_mcp_and_sandbox(tmp_path: Path):
    drv = _CountingDriver()
    settings = TocoSettings(
        repo_root=tmp_path,
        data_dir=tmp_path / "data",
        knowledge_base_dir=tmp_path / "kb",
        allow_sibling_dev_fallbacks=False,
    )
    rt = TocoRuntime(
        settings,
        driver=drv,
        decision_client=AlwaysCenterDecisionClient(),
        session_title="tap_count_test",
    )
    server = build_mcp_server(rt)

    async def _run() -> None:
        # count=2 routes to double_tap
        r2 = await server.call_tool("tap", {"x": 500, "y": 500, "count": 2, "interval_ms": 25, "wait_after_s": 0.0})
        e2 = json.loads(r2.content[0].text)
        assert e2["ok"] is True and e2["data"]["count"] == 2
        assert len(drv.double_tap_calls) == 1 and drv.double_tap_calls[0][2] == 25

        # count=4 taps 4 times in sequence
        before = len(drv.tap_calls)
        r4 = await server.call_tool("tap", {"x": 500, "y": 500, "count": 4, "interval_ms": 5, "wait_after_s": 0.0})
        e4 = json.loads(r4.content[0].text)
        assert e4["ok"] is True and e4["data"]["count"] == 4
        assert len(drv.tap_calls) - before == 4

        # Sandbox multi-tap count=3
        before_sb = len(drv.tap_calls)
        res = rt.script_runner.run_script(
            'tap(xy=[500, 500], count=3, interval_ms=5, wait="instant")',
            profile="full",
            sleep_fn=lambda _: None,
        )
        assert res["status"] == "ok", res
        assert len(drv.tap_calls) - before_sb == 3

        # Pure-touch type_text in MCP calls gboard_chip with clear_first=False, press_enter=False
        captured: dict[str, Any] = {}
        orig_tt = rt.actions.type_text

        def _spy_tt(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return orig_tt(*args, **kwargs)

        rt.actions.type_text = _spy_tt  # type: ignore[method-assign]
        tt_res = await server.call_tool("type_text", {"text": "纯牛奶", "wait_after_s": 0.0})
        tt_env = json.loads(tt_res.content[0].text)
        assert tt_env["tool"] == "type_text"
        assert captured["kwargs"]["method"] == "gboard_chip"
        assert captured["kwargs"]["clear_first"] is False
        assert captured["kwargs"]["press_enter"] is False

    try:
        asyncio.run(_run())
    finally:
        rt.close()


def test_backend_l2_hard_block_on_l3_only_mcp_tools(tmp_path: Path):
    settings = TocoSettings(
        repo_root=tmp_path,
        data_dir=tmp_path / "data",
        knowledge_base_dir=tmp_path / "kb",
        allow_sibling_dev_fallbacks=False,
    )
    rt = TocoRuntime(
        settings,
        driver=_CountingDriver(),
        decision_client=AlwaysCenterDecisionClient(),
        session_title="l2_guard_test",
    )
    server = build_mcp_server(rt)

    # Create a tiny valid transcript so inspect_subagent_brief succeeds when authorized
    brain_root = tmp_path / "brain"
    conv_dir = brain_root / "conv1234" / ".system_generated" / "logs"
    conv_dir.mkdir(parents=True)
    (conv_dir / "transcript.jsonl").write_text(
        json.dumps({"role": "user", "content": "hi"}) + "\n",
        encoding="utf-8",
    )

    async def _run() -> None:
        # 1. Idle (L3 direct mode): all 3 L3-only tools work without supervisor_token
        r_save = await server.call_tool(
            "save_app_roadbook",
            {"slug": "demo_app", "app_name": "演示应用", "index_body": "# 演示应用"},
        )
        assert json.loads(r_save.content[0].text)["ok"] is True

        # 2. Start supervised subtask -> enters worker_active
        r_start = await server.call_tool("subtask_control", {"action": "start", "goal": "探路测试"})
        tok = json.loads(r_start.content[0].text)["data"]["supervisor_token"]
        assert tok

        # 3. Without token (L2 worker attempting forbidden call) -> hard blocked with L3_ONLY_FORBIDDEN!
        for tool_name, args in [
            ("save_app_roadbook", {"slug": "evil_app", "app_name": "越权写入", "index_body": "# bad"}),
            ("add_user_tip", {"app": "demo_app", "tip": "L2 不得写入"}),
            ("inspect_subagent_brief", {"conversation_id": "conv1234", "brain_root": str(brain_root)}),
        ]:
            blk = await server.call_tool(tool_name, args)
            blk_env = json.loads(blk.content[0].text)
            assert blk_env["ok"] is False
            assert blk_env["status"] == "blocked"
            assert blk_env["error_code"] == "L3_ONLY_FORBIDDEN"

        # Confirm nothing was written to disk by blocked calls
        assert not (tmp_path / "kb" / "apps" / "evil_app").exists()

        # 4. With valid supervisor_token (L3 caller during active subtask) -> allowed!
        ok_tip = await server.call_tool(
            "add_user_tip",
            {"app": "demo_app", "tip": "用户偏好：默认排序优先", "supervisor_token": tok},
        )
        assert json.loads(ok_tip.content[0].text)["ok"] is True

        ok_brief = await server.call_tool(
            "inspect_subagent_brief",
            {"conversation_id": "conv1234", "brain_root": str(brain_root), "supervisor_token": tok},
        )
        assert json.loads(ok_brief.content[0].text)["ok"] is True

        # 5. After takeover -> L3 direct control, no token required
        await server.call_tool("subtask_control", {"action": "takeover", "supervisor_token": tok})
        ok_after_takeover = await server.call_tool(
            "add_user_tip",
            {"app": "demo_app", "tip": "接管后补记一条经验"},
        )
        assert json.loads(ok_after_takeover.content[0].text)["ok"] is True

        await server.call_tool("subtask_control", {"action": "finish", "supervisor_token": tok})

    try:
        asyncio.run(_run())
    finally:
        rt.close()


def test_extract_items_and_distill_prompt_updates():
    prompts_seen: list[str] = []

    class _CaptureDecision:
        def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
            for item in payload.get("input") or []:
                if item.get("type") == "text":
                    prompts_seen.append(str(item.get("text") or ""))
            ans = {qid: {"noul": 0.9} for qid in (payload.get("questions") or {})}
            return {"api_ok": True, "http_status": 200, "response": {"answers": ans, "usage": {}}}

    dec = _CaptureDecision()
    im = Image.new("RGB", (360, 800), (240, 240, 240))
    blocks = [{"text": "纯牛乃16盒", "x0": 0.1, "y0": 0.3, "x1": 0.5, "y1": 0.36}]
    extract_items(
        dec,
        im,
        ocr_runner=lambda ps: ([{"path": ps[0], "width": 360, "height": 800, "blocks": blocks}], 1.0),
    )
    assert any("OCR" in p and ("错别字" in p or "错字" in p or "误差" in p) for p in prompts_seen)

    prompts_seen.clear()
    decision_filter(dec, ["纯牛乃 16盒"], "保留牛奶")
    assert any("OCR" in p and ("错别字" in p or "错字" in p or "误差" in p) for p in prompts_seen)

    prompts_seen.clear()
    distill(dec, ["设备电池健康度 96%，循环次数 82 次"], topic="电池健康度", pick_images=False)
    joined = "\n".join(prompts_seen)
    assert "限购" not in joined and "有效期" not in joined
    assert "核心事实" in joined


def test_decision_pick_images_and_distill_register_snapshots_and_live_capture_defaults(tmp_path: Path):
    payloads: list[dict[str, Any]] = []

    class _MockDecision:
        def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
            payloads.append(payload)
            qs = payload.get("questions") or {}
            ans: dict[str, Any] = {}
            for qid, spec in qs.items():
                if spec.get("type") == "choice":
                    opts = spec.get("options") or {}
                    first_k = next(iter(opts.keys()), None)
                    ans[qid] = {"choice": first_k, "score": 0.92}
                elif qid == "keep":
                    # Approve every frame so collages are built when >=2 frames
                    ans[qid] = {"noul": 0.91}
                else:
                    ans[qid] = {"noul": 0.88}
            return {"api_ok": True, "http_status": 200, "response": {"answers": ans, "usage": {}}}

    class _DistinctFrameDriver(_CountingDriver):
        def __init__(self) -> None:
            super().__init__()
            self._frame_seq = 0

        def screenshot(self) -> Image.Image:
            self._frame_seq += 1
            c = (40 + (self._frame_seq * 37) % 180, 60 + (self._frame_seq * 53) % 160, 80 + (self._frame_seq * 29) % 150)
            return Image.new("RGB", (360, 800), c)

    drv = _DistinctFrameDriver()
    settings = TocoSettings(
        repo_root=tmp_path,
        data_dir=tmp_path / "data",
        knowledge_base_dir=tmp_path / "kb",
        allow_sibling_dev_fallbacks=False,
    )
    rt = TocoRuntime(
        settings,
        driver=drv,
        decision_client=_MockDecision(),
        session_title="sandbox_snapshots_and_ask_test",
    )
    try:
        # 1. decision_pick_images registers collages across repeated calls without overwriting,
        #    and registers single picked frame (from longshot.frames) when no collage is needed.
        code_pick = """
with longshot("prod") as shot:
    swipe("up", wait="instant")
    swipe("up", wait="instant")
p1 = decision_pick_images(shot.frames[:2], "配料表与营养成分")
p2 = decision_pick_images(shot.frames[1:], "商品主图规格")
p3 = decision_pick_images(shot.frames, "包装标签", max_images=1, tag="single_label")
result = {
    "p1_ctags": [c.tag for c in p1["collages"]],
    "p2_ctags": [c.tag for c in p2["collages"]],
    "p3_ftags": [f.tag for f in p3["picked_frames"]],
    "p3_collages": len(p3["collages"]),
}
"""
        res = rt.script_runner.run_script(code_pick, profile="full", sleep_fn=lambda _: None)
        assert res["status"] == "ok", res
        snaps = res["snapshots"]
        r = res["result"]
        assert len(r["p1_ctags"]) == 1 and len(r["p2_ctags"]) == 1
        assert r["p1_ctags"][0] != r["p2_ctags"][0]
        assert r["p1_ctags"][0] in snaps and Path(snaps[r["p1_ctags"][0]]["path"]).exists()
        assert r["p2_ctags"][0] in snaps and Path(snaps[r["p2_ctags"][0]]["path"]).exists()
        assert r["p3_collages"] == 0 and len(r["p3_ftags"]) == 1
        assert r["p3_ftags"][0] in snaps and Path(snaps[r["p3_ftags"][0]]["path"]).exists()

        # 2. distill(..., pick_images=True) registers collage into snapshots and exposes snapshot_tags
        code_distill = """
f1 = snapshot("d1")
f2 = snapshot("d2")
out = distill([f1, f2], topic="配料表", max_images=2, pick_images=True)
result = out
"""
        res_d = rt.script_runner.run_script(code_distill, profile="full", sleep_fn=lambda _: None)
        assert res_d["status"] == "ok", res_d
        d_snaps = res_d["snapshots"]
        d_out = res_d["result"]
        assert d_out.get("snapshot_tags"), d_out
        for st in d_out["snapshot_tags"]:
            assert st in d_snaps and Path(d_snaps[st]["path"]).exists()

        # 3. decision_ask / decision_choose auto-capture live screen when frame=None & text_context=None,
        #    and stay pure-text when text_context is supplied without frame.
        payloads.clear()
        code_ask = """
a_live = decision_ask("当前页是否为商品详情页？")
c_live = decision_choose("当前页面属于哪一类？", {"list": "列表", "detail": "详情"})
a_text = decision_ask("这段文字是否包含维生素D3？", text_context="每粒含维生素D3 400IU")
c_text = decision_choose("属于哪类补剂？", ["单方VD", "复合AD"], text_context="纯维生素D3滴剂")
result = {"a_live": a_live, "c_live": c_live, "a_text": a_text, "c_text": c_text}
"""
        res_a = rt.script_runner.run_script(code_ask, profile="full", sleep_fn=lambda _: None)
        assert res_a["status"] == "ok", res_a
        assert len(payloads) == 4
        # First two calls (omitted frame & text_context) MUST include an image input part
        assert any(p.get("type") == "image" for p in payloads[0]["input"])
        assert any(p.get("type") == "image" for p in payloads[1]["input"])
        # Last two calls (text_context only) MUST stay pure text (no image part)
        assert not any(p.get("type") == "image" for p in payloads[2]["input"])
        assert not any(p.get("type") == "image" for p in payloads[3]["input"])
    finally:
        rt.close()


def test_zero_duplication_prompt_layering_and_run_script_api_reference(tmp_path: Path):
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=_CountingDriver(),
        decision_client=AlwaysCenterDecisionClient(),
        session_title="prompt_layering_test",
    )
    server = build_mcp_server(rt)

    async def _check() -> None:
        tools = await server.list_tools()
        by_name = {t.name: t for t in tools}
        rs_desc = by_name["run_script"].description or ""
        # Single source of truth: run_script docstring documents full signatures & return schemas
        for needle in (
            "decision_pick_images(frames, criteria, max_images=None, collage=True, tag=None)",
            "picked_indices",
            "decision_ask(question, frame=None, text_context=None)",
            "decision_choose(question, choices, frame=None, text_context=None)",
            "distill(inputs, topic, max_images=3, *, pick_images=False)",
            "snapshot_tags",
            "SwipeResult",
            "ItemProxy",
        ):
            assert needle in rs_desc, f"run_script docstring missing `{needle}`"

    try:
        asyncio.run(_check())
    finally:
        rt.close()

    skill_md = (REPO_ROOT / ".agents/plugins/toco/skills/toco-android/SKILL.md").read_text(encoding="utf-8")
    cmd_md = (REPO_ROOT / ".agents/plugins/toco/agents/toco-commander.md").read_text(encoding="utf-8")
    op_md = (REPO_ROOT / ".agents/plugins/toco/agents/toco-operator.md").read_text(encoding="utf-8")

    # Commander encourages reading SKILL.md & run_script.json instead of telling model to skip SKILL.md
    assert "无需再额外" not in cmd_md
    assert "SKILL.md" in cmd_md and "run_script.json" in cmd_md
    # SKILL.md & Operator delegate full primitive signatures to run_script.json
    assert "run_script.json" in skill_md
    assert "run_script.json" in op_md
