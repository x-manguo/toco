"""Phase 3 v5.2 unit tests: 3-tier Cold/Warm/Hot roadbook + MCP run_script / dual-mode supervision."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from PIL import Image

from toco.config import TocoSettings
from toco.core.types import DeviceIdentity
from toco.devices.base import DeviceDriver
from toco.hosts.mcp_server import build_mcp_server
from toco.runtime.controller import TocoRuntime
from toco.tools.roadbook_v2 import RoadbookV2Manager


class _StubDecision:
    def __init__(self, handler=None):
        self.handler = handler

    def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        qs = payload["questions"]
        if self.handler:
            ans = self.handler(payload)
        else:
            ans = {}
            for qid in qs:
                if qid.startswith("f_"):
                    idx = int(qid.split("_")[1])
                    ans[qid] = {"noul": 0.90 if idx == 0 else 0.15}
                elif qid in ("target_exist", "precondition_ok", "ans"):
                    ans[qid] = {"noul": 0.95}
                elif qid in ("target_x", "target_y"):
                    probs = {f"{i:02d}": 0.001 for i in range(50)}
                    probs["25"] = 0.92
                    ans[qid] = {"choice": "25", "confidence": 0.92, "probabilities": probs}
                elif qid == "popup_present":
                    ans[qid] = {"noul": 0.02}
                elif qid == "popup_kind":
                    ans[qid] = {"choice": "none", "confidence": 0.98}
                else:
                    ans[qid] = {"noul": 0.05}
        return {
            "api_ok": True,
            "http_status": 200,
            "latency_ms": 5.0,
            "response": {"answers": ans, "usage": {"total_input_tokens": 200}},
        }

    def health_probe(self) -> dict[str, Any]:
        return {"ok": True}


class _DummyDriver(DeviceDriver):
    def __init__(self):
        self.taps = 0

    def identity(self) -> DeviceIdentity:
        return DeviceIdentity(
            driver="adb", serial="mock", model="Pixel_8a", manufacturer="Google",
            android_version="15", logical_display_id="0", physical_display_id="0",
            screen_width=360, screen_height=720, capabilities=[],
        )

    def screenshot(self) -> Image.Image:
        return Image.new("RGB", (360, 720), (240 + (self.taps % 10), 240, 245))

    def foreground_app(self) -> dict[str, str | None]:
        return {"package": "com.sinovatech.unicom.ui", "activity": ".Main", "window": None}

    def tap(self, x_px: int, y_px: int) -> None:
        self.taps += 1

    def long_press(self, x_px: int, y_px: int, duration_ms: int = 800) -> None:
        self.taps += 1

    def swipe(self, x1_px: int, y1_px: int, x2_px: int, y2_px: int, duration_ms: int = 350) -> None:
        self.taps += 1

    def press_key(self, key: str) -> None:
        self.taps += 1

    def paste(self) -> None: ...
    def select_all_and_delete(self) -> None: ...
    def set_clipboard(self, text: str) -> dict[str, Any]: return {"ok": True}
    def check_health(self) -> dict[str, Any]: return {"ok": True}


def test_cold_to_warm_memory_and_promotion_threshold(tmp_path: Path):
    mgr = RoadbookV2Manager(
        kb_dir=tmp_path / "kb",
        traces_dir=tmp_path / "traces",
        decision_client=_StubDecision(),
        promotion_threshold=3,
    )

    # Launcher / trivial <2 step runs are ignored ($0 hygiene)
    r_ign = mgr.record_episode_trace(
        package="com.google.android.apps.nexuslauncher",
        app_name="桌面",
        goal="回到桌面",
        path_steps=["press_key(HOME)", "swipe(up)"],
    )
    assert r_ign["recorded"] is False

    r_short = mgr.record_episode_trace(
        package="com.sinovatech.unicom.ui",
        app_name="中国联通",
        goal="单步",
        path_steps=["tap(我的)"],
    )
    assert r_short["recorded"] is False

    # Record 1st real run in a rare SIM carrier app
    r1 = mgr.record_episode_trace(
        package="com.sinovatech.unicom.ui",
        app_name="中国联通",
        goal="查询当前SIM卡话费余额",
        path_steps=["打开中国联通", "点「服务」", "点「查询」", "点「话费余额」"],
        notes=["登录需短信验证码"],
        pitfalls=["启动有3秒开屏广告"],
    )
    assert r1["recorded"] is True and r1["promotion_ready"] is False

    # Query 2 months later -> automatically hits L1 warm memory!
    q1 = mgr.query_roadbook("中国联通", goal="查剩余流量或话费余额")
    assert q1["found"] is True
    assert q1["tier"] == "warm_memory"
    assert "话费余额" in q1["warm_summary"]
    assert "开屏广告" in q1["warm_summary"]
    assert q1["promotion_suggested"] is False

    # After 2 more runs -> reaches promotion threshold (>= 3)
    for g in ("查本月流量", "查话费账单"):
        mgr.record_episode_trace(
            package="com.sinovatech.unicom.ui",
            app_name="中国联通",
            goal=g,
            path_steps=["打开中国联通", "点「服务」", f"点「{g}」"],
        )
    q3 = mgr.query_roadbook("中国联通", goal="查余额")
    assert q3["trace_count"] == 3
    assert q3["promotion_suggested"] is True
    assert q3["promotion_hint"] is not None


def test_folder_roadbook_bm25_decision_rerank_and_transparent_macros(tmp_path: Path):
    mgr = RoadbookV2Manager(
        kb_dir=tmp_path / "kb",
        traces_dir=tmp_path / "traces",
        decision_client=_StubDecision(),
    )
    w_res = mgr.save_app_roadbook(
        slug="shopdemo",
        app_name="商城示例",
        alias="shop",
        packages=["com.example.shopdemo"],
        index_body="# 商城示例\n\n## 页面导航地图\n- `reviews`：评价页\n",
        pages={
            "reviews": {"title": "商品评价页", "aliases": ["评价", "最新", "追评"], "summary": "点击最新或追评筛选标签", "body": "点击最新或追评筛选标签"},
            "search": {"title": "搜索输入页", "aliases": ["搜索", "关键词"], "summary": "搜索框输入提交", "body": "点顶部搜索框输入后点红色搜索"},
            "cart": {"title": "购物车与结算", "aliases": ["购物车", "付款"], "summary": "敏感支付节点", "body": "结算页属于敏感支付节点"},
            "orders": {"title": "我的订单列表", "aliases": ["订单", "物流"], "summary": "个人中心查物流", "body": "个人中心查看物流进度"},
        },
        macros_code='ALIAS = "shop"\n\ndef shop_ping():\n    tap(exact_text="确定", wait="instant")\n    return "pong"\n',
    )
    assert w_res["ok"] is True

    q_app = mgr.query_roadbook("商城示例", goal="查看商品最新评价和追评", top_k_nodes=2)
    assert q_app["tier"] == "app_folder"
    assert any(p["id"] == "reviews" for p in q_app["pages"])
    assert "shop_ping" in q_app["macros_source"]


def test_mcp_server_registers_run_script_query_roadbook_and_dual_supervision(tmp_path: Path):
    settings = TocoSettings(
        repo_root=tmp_path,
        data_dir=tmp_path / "data",
        knowledge_base_dir=tmp_path / "kb",
    )
    rt = TocoRuntime(settings=settings, driver=_DummyDriver(), decision_client=_StubDecision())
    # Seed a folder roadbook macro so run_script globally mounts `macros.shop.custom_tap()`
    rt.roadbook_v2.save_app_roadbook(
        slug="shopdemo",
        app_name="商城示例",
        alias="shop",
        packages=["com.example.shopdemo"],
        index_body="# 商城示例\n",
        macros_code='ALIAS = "shop"\n\ndef custom_tap():\n    tap(intent="确认按钮", wait="instant")\n    return 42\n',
    )

    server = build_mcp_server(rt)
    tool_names = set(server._tool_manager._tools.keys())
    assert "run_script" in tool_names
    assert "query_roadbook" in tool_names
    assert "save_app_roadbook" in tool_names
    assert "add_user_tip" in tool_names
    assert "write_hot_roadbook" not in tool_names
    assert "run_python" in tool_names

    # Invoke `subtask_control` with autonomous vs strict supervision defaults
    fn_sub = server._tool_manager._tools["subtask_control"].fn
    out_auto = fn_sub(action="start", goal="只读查联通余额", supervision="autonomous")
    pkt_auto = json.loads(out_auto[0].text)
    assert pkt_auto["data"]["checkpoint_every"] == 25
    assert pkt_auto["data"]["supervision_mode"] == "autonomous"

    fn_sub(action="finish", supervisor_token=pkt_auto["data"]["supervisor_token"])
    out_strict = fn_sub(action="start", goal="高风险修改设置", supervision="strict")
    pkt_strict = json.loads(out_strict[0].text)
    assert pkt_strict["data"]["checkpoint_every"] == 9
    assert pkt_strict["data"]["supervision_mode"] == "strict"
    fn_sub(action="finish", supervisor_token=pkt_strict["data"]["supervisor_token"])

    # Invoke `run_script` with folder roadbook macro globally mounted at `macros.shop.custom_tap`
    fn_rs = server._tool_manager._tools["run_script"].fn
    out_rs = fn_rs(
        code='v = macros.shop.custom_tap()\npress_key("BACK", wait="instant")\nresult = v',
        summary="测试目录路书宏注入与自动记录L0冷轨迹",
        profile="full",
        app="商城示例",
        include_screenshot=False,
    )
    pkt_rs = json.loads(out_rs[0].text)
    assert pkt_rs["ok"] is True
    assert pkt_rs["data"]["result"] == 42
    # Cost/token billing MUST NOT leak into MCP LLM output!
    assert "cost_usd" not in pkt_rs["data"]
    # Verify $0 L0 trace got recorded automatically for foreground package `com.sinovatech.unicom.ui`!
    q_trace = rt.roadbook_v2.query_roadbook("com.sinovatech.unicom.ui")
    assert q_trace["found"] is True and q_trace["tier"] == "warm_memory"
