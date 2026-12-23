"""v5.3 unit tests: Folder-based Roadbook, AST Glass-Box Macros, Hybrid Search, add_user_tip, and Silent Global Sandbox Loading."""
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
from toco.tools.roadbook_v2 import RoadbookV2Manager, inspect_macros_source, parse_frontmatter


class _SemanticStubDecision:
    """Stub Decision-2 client recording call counts & allowing custom per-item semantic scoring."""

    def __init__(self, scorer=None):
        self.scorer = scorer
        self.calls: list[dict[str, Any]] = []

    def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(payload)
        qs = payload["questions"]
        input_txt = ""
        for part in payload.get("input") or []:
            if part.get("type") == "text":
                input_txt += part.get("text", "") + "\n"

        # Parse 1-based numbered items from `decision_filter` prompt: `[01] ...` -> 0-based index `0`
        item_map: dict[int, str] = {}
        for ln in input_txt.splitlines():
            s = ln.strip()
            if s.startswith("[") and "]" in s:
                idx_s, rest = s[1:].split("]", 1)
                if idx_s.isdigit():
                    item_map[int(idx_s) - 1] = rest.strip()

        ans: dict[str, Any] = {}
        for qid in qs:
            if qid.startswith("f_"):
                idx = int(qid.split("_")[1])
                text = item_map.get(idx, "")
                if self.scorer:
                    score = float(self.scorer(idx, text))
                else:
                    score = 0.90 if idx == 0 else 0.10
                ans[qid] = {"noul": score}
            elif qid in ("target_exist", "precondition_ok", "ans"):
                ans[qid] = {"noul": 0.95}
            elif qid in ("target_x", "target_y"):
                probs = {f"{i:02d}": 0.001 for i in range(50)}
                probs["25"] = 0.92
                ans[qid] = {"choice": "25", "confidence": 0.92, "probabilities": probs}
            elif qid == "popup_present":
                ans[qid] = {"noul": 0.01}
            elif qid == "popup_kind":
                ans[qid] = {"choice": "none", "confidence": 0.99}
            else:
                ans[qid] = {"noul": 0.05}

        return {
            "api_ok": True,
            "http_status": 200,
            "latency_ms": 4.0,
            "response": {"answers": ans, "usage": {"total_input_tokens": 180}},
        }

    def health_probe(self) -> dict[str, Any]:
        return {"ok": True}


class _DummyDriver(DeviceDriver):
    def __init__(self):
        self.actions = 0

    def identity(self) -> DeviceIdentity:
        return DeviceIdentity(
            driver="adb", serial="mock", model="Pixel_8a", manufacturer="Google",
            android_version="15", logical_display_id="0", physical_display_id="0",
            screen_width=360, screen_height=720, capabilities=[],
        )

    def screenshot(self) -> Image.Image:
        return Image.new("RGB", (360, 720), (242, 244, 248))

    def foreground_app(self) -> dict[str, str | None]:
        return {"package": "com.example.shopdemo", "activity": ".Home", "window": None}

    def tap(self, x_px: int, y_px: int) -> None:
        self.actions += 1

    def long_press(self, x_px: int, y_px: int, duration_ms: int = 800) -> None:
        self.actions += 1

    def swipe(self, x1_px: int, y1_px: int, x2_px: int, y2_px: int, duration_ms: int = 350) -> None:
        self.actions += 1

    def press_key(self, key: str) -> None:
        self.actions += 1

    def paste(self) -> None: ...
    def select_all_and_delete(self) -> None: ...
    def set_clipboard(self, text: str) -> dict[str, Any]: return {"ok": True}
    def check_health(self) -> dict[str, Any]: return {"ok": True}


def test_frontmatter_and_ast_macro_inspector():
    md = (
        "---\n"
        "id: wireless_debugging\n"
        "title: 无线调试\n"
        "parent: developer_options\n"
        "aliases: [无线adb, 配对码]\n"
        "---\n"
        "# 无线调试\n正文内容\n"
    )
    meta, body = parse_frontmatter(md)
    assert meta["id"] == "wireless_debugging"
    assert meta["parent"] == "developer_options"
    assert meta["aliases"] == ["无线adb", "配对码"]
    assert body.startswith("# 无线调试")

    short_src = (
        'ALIAS = "shop"\n\n'
        'def _helper():\n'
        '    return "ok"\n\n'
        'def search(keyword):\n'
        '    """执行搜索。"""\n'
        '    return _helper()\n'
    )
    info = inspect_macros_source(short_src, namespace_prefix="macros.shop")
    assert info["ok"] is True
    assert info["aliases"] == ["shop"]
    assert info["is_short"] is True
    assert len(info["functions"]) == 1
    assert info["functions"][0]["call"] == "macros.shop.search"
    # Sliced source automatically includes referenced private `_helper`!
    assert "def _helper():" in info["functions"][0]["source"]
    assert "def search(keyword):" in info["functions"][0]["source"]


def test_folder_roadbook_short_vs_long_macro_unboxing_and_ast_guard(tmp_path: Path):
    dec = _SemanticStubDecision()
    mgr = RoadbookV2Manager(kb_dir=tmp_path / "kb", traces_dir=tmp_path / "traces", decision_client=dec)

    # Reject unsafe macro code BEFORE writing anything to disk
    bad = mgr.save_app_roadbook(
        slug="bad_app",
        app_name="危险应用",
        macros_code="import os\ndef boom():\n    return os.listdir('.')\n",
    )
    assert bad["ok"] is False
    assert not (tmp_path / "kb" / "apps" / "bad_app").exists()

    # Short macro file (<=30 lines, <=3 funcs) -> auto-inlined on overview!
    ok_short = mgr.save_app_roadbook(
        slug="shopdemo",
        app_name="商城示例",
        alias="shop",
        packages=["com.example.shopdemo"],
        index_body="# 商城示例\n\n## 用户个人经验（最高优先级）\n- 优先看官方补贴\n",
        pages={
            "home": {"title": "首页", "summary": "搜索栏与频道", "body": "点搜索框"},
            "detail": {"title": "商品详情", "parent": "home", "summary": "长截屏", "body": "见看了又看停止"},
        },
        macros_code='ALIAS = "shop"\ndef search(q):\n    """顶部搜关键词"""\n    type_text(q)\n',
    )
    assert ok_short["ok"] is True

    ov = mgr.query_roadbook("商城示例")
    assert ov["tier"] == "app_folder"
    assert ov["mode"] == "overview"
    assert ov["macros_mode"] == "full_source"
    assert "def search(q):" in ov["macros_source"]
    assert ov["user_tips"] == ["优先看官方补贴"]
    assert len(dec.calls) == 0  # Overview uses 0 Decision calls!

    # Direct page read uses 0 Decision calls & builds breadcrumb from `parent`
    direct = mgr.query_roadbook("shop", pages=["detail"])
    assert direct["mode"] == "direct_pages"
    assert direct["pages"][0]["parent_chain"] == ["home", "detail"]
    assert direct["pages"][0]["breadcrumb"] == "首页 > 商品详情"
    assert len(dec.calls) == 0

    # Long macro file (>3 funcs) -> catalog on overview, AST sliced source when requested!
    long_macro_src = 'ALIAS = "big"\n\n' + "\n\n".join(
        f'def fn_{i}(x):\n    """功能 {i} 说明"""\n    wait("instant")\n    return {i}\n'
        for i in range(5)
    )
    mgr.save_app_roadbook(slug="big_app", app_name="大应用", alias="big", macros_code=long_macro_src)
    ov_long = mgr.query_roadbook("大应用")
    assert ov_long["macros_mode"] == "catalog"
    assert ov_long["macros_source"] == ""
    assert len(ov_long["macros_catalog"]) == 5

    sliced = mgr.query_roadbook("大应用", macros=["big.fn_3"])
    assert sliced["macros_mode"] == "sliced_source"
    assert "def fn_3(x):" in sliced["macros_source"]
    assert "def fn_0(x):" not in sliced["macros_source"]


def test_add_user_tip_idempotent_and_preserved_across_index_updates(tmp_path: Path):
    mgr = RoadbookV2Manager(kb_dir=tmp_path / "kb", traces_dir=tmp_path / "traces")
    r1 = mgr.add_user_tip("比价示例", "搜索商品优先按默认排序，不要按最新排序", slug="dealdemo", alias="dealdemo")
    assert r1["ok"] is True and r1["added"] is True and r1["total_tips"] == 1

    # Duplicate tip is idempotent
    r2 = mgr.add_user_tip("dealdemo", "搜索商品优先按默认排序，不要按最新排序")
    assert r2["ok"] is True and r2["added"] is False and r2["total_tips"] == 1

    # Second distinct tip appends cleanly
    r3 = mgr.add_user_tip("比价示例", "不要点底部红色直达链接")
    assert r3["ok"] is True and r3["added"] is True and r3["total_tips"] == 2

    # Updating index_body via save_app_roadbook preserves existing user tips by default!
    mgr.save_app_roadbook(
        slug="dealdemo",
        index_body="# 比价示例新版导航\n\n## 页面导航地图\n- `search`: 搜索页\n",
    )
    ov = mgr.query_roadbook("dealdemo")
    assert len(ov["user_tips"]) == 2
    assert any("默认排序" in t for t in ov["user_tips"])
    assert any("直达链接" in t for t in ov["user_tips"])


def test_hybrid_search_zero_lexical_overlap_large_app_and_global_search(tmp_path: Path):
    # Semantic stub scores `battery_usage` high even when query has ZERO overlapping chars!
    dec = _SemanticStubDecision(
        scorer=lambda _i, txt: 0.94 if ("battery_usage" in txt or "默认排序" in txt) else 0.08
    )
    mgr = RoadbookV2Manager(kb_dir=tmp_path / "kb", traces_dir=tmp_path / "traces", decision_client=dec)

    mgr.save_app_roadbook(
        slug="android_settings",
        app_name="设置",
        alias="settings",
        pages={
            "home": {"title": "设置首页", "summary": "顶层设置", "body": "网络/蓝牙/电池"},
            "bluetooth": {"title": "蓝牙", "parent": "home", "summary": "配对耳机键盘", "body": "已连接设备"},
            "battery_usage": {
                "title": "应用电池用量",
                "parent": "home",
                "path": "设置首页 > 应用 > 应用电池用量",
                "summary": "管理应用耗电策略",
                "body": "可设为受限以阻止应用持续消耗电量",
            },
            "wireless_debugging": {
                "title": "无线调试",
                "parent": "home",
                "aliases": ["无线adb", "配对码"],
                "summary": "查看调试端口",
                "body": "开启无线调试查看IP端口",
            },
        },
        macros_code='ALIAS = "settings"\ndef search_setting(q):\n    """顶部搜设置项"""\n    type_text(q)\n',
    )
    mgr.add_user_tip("比价示例", "搜索商品优先按默认排序", slug="dealdemo")

    # 1. Zero-lexical-overlap semantic search inside Settings
    res = mgr.query_roadbook("设置", goal="不让某软件在后台偷偷跑")
    assert res["mode"] == "hybrid_search"
    assert res["pages"][0]["id"] == "battery_usage"
    assert res["pages"][0]["breadcrumb"] == "设置首页 > 应用 > 应用电池用量"
    assert "content" in res["pages"][0]

    # 2. `outline_only=True` strips full body content to save tokens
    res_out = mgr.query_roadbook("设置", goal="无线adb配对码", outline_only=True, use_decision_rerank=False)
    assert res_out["pages"][0]["id"] == "wireless_debugging"
    assert "content" not in res_out["pages"][0]

    # 3. Cross-App global search (`app=None`) finds tips & pages across different apps!
    glob = mgr.query_roadbook(app=None, goal="值得买按什么排序最靠谱")
    assert glob["tier"] == "global_search"
    assert glob["found"] is True
    assert any(h["kind"] == "user_tip" and h["app_slug"] == "dealdemo" for h in glob["hits"])

    # 4. Huge App (>60 pages): BM25 stage-1 pre-filters to <=60 candidates before Decision-2!
    huge_pages = {
        f"page_{i:03d}": {"title": f"普通设置项{i}", "parent": "home", "summary": f"无关项{i}", "body": f"说明{i}"}
        for i in range(75)
    }
    huge_pages["home"] = {"title": "首页", "summary": "根页面", "body": "总入口"}
    huge_pages["target_nfc"] = {
        "title": "NFC 与非接触式付款",
        "parent": "home",
        "aliases": ["交通卡", "门禁卡"],
        "summary": "开关NFC刷卡功能",
        "body": "开启NFC后可刷公交卡和门禁",
    }
    mgr.save_app_roadbook(slug="mega_settings", app_name="超级设置", pages=huge_pages)
    dec.calls.clear()
    huge_res = mgr.query_roadbook("超级设置", goal="打开刷门禁卡的NFC开关")
    assert huge_res["pages"][0]["id"] == "target_nfc"
    assert len(dec.calls) >= 1
    # Verify Decision-2 received <= 60 candidates, NOT all 77 pages!
    total_q = sum(len(c["questions"]) for c in dec.calls)
    assert total_q <= 60


def test_silent_global_macro_loading_in_sandbox_without_import_or_app_arg(tmp_path: Path):
    settings = TocoSettings(
        repo_root=tmp_path,
        data_dir=tmp_path / "data",
        knowledge_base_dir=tmp_path / "kb",
    )
    rt = TocoRuntime(settings=settings, driver=_DummyDriver(), decision_client=_SemanticStubDecision())
    server = build_mcp_server(rt)

    tool_names = set(server._tool_manager._tools.keys())
    assert {"query_roadbook", "add_user_tip", "save_app_roadbook", "run_script"} <= tool_names

    fn_save = server._tool_manager._tools["save_app_roadbook"].fn
    fn_tip = server._tool_manager._tools["add_user_tip"].fn
    fn_query = server._tool_manager._tools["query_roadbook"].fn
    fn_run = server._tool_manager._tools["run_script"].fn

    # 1. Save custom device macro via `_device`
    out_dev = fn_save(
        slug="_device",
        macros_code=(
            'def device_ping(tag):\n'
            '    """测试设备宏"""\n'
            '    press_key("HOME", wait="instant")\n'
            '    return f"dev:{tag}"\n'
        ),
    )
    assert json.loads(out_dev[0].text)["ok"] is True

    # Query `_device` transparently
    q_dev = json.loads(fn_query(app="_device", include_macros=True)[0].text)
    assert q_dev["data"]["tier"] == "device_macros"
    assert "def device_ping(tag):" in q_dev["data"]["macros_source"]

    # 2. Save ShopDemo folder roadbook with ALIAS="shop" calling both internal `_fmt` and device macro `macros.device_ping`!
    out_pdd = fn_save(
        slug="shopdemo",
        app_name="商城示例",
        alias="shop",
        packages=["com.example.shopdemo"],
        macros_code=(
            'ALIAS = "shop"\n'
            'def _fmt(s):\n'
            '    return f"[{s}]"\n'
            'def quick_check(name):\n'
            '    """调用设备宏并返回拼接结果"""\n'
            '    d = macros.device_ping(name)\n'
            '    return _fmt(d)\n'
        ),
    )
    assert json.loads(out_pdd[0].text)["ok"] is True

    # Add user tip via MCP tool
    out_tip = fn_tip(app="商城示例", tip="官方补贴优先选官方旗店")
    assert json.loads(out_tip[0].text)["ok"] is True

    # 3. Call `run_script` WITHOUT `app=` and WITHOUT any `import` -> `macros.shop.*` & `macros.shopdemo.*` work silently!
    out_rs = fn_run(
        code='result = [macros.shop.quick_check("milk"), macros.shopdemo.quick_check("tea")]',
        summary="验证静默全局加载App与设备宏",
        profile="full",
        include_screenshot=False,
    )
    pkt = json.loads(out_rs[0].text)
    assert pkt["ok"] is True
    assert pkt["data"]["result"] == ["[dev:milk]", "[dev:tea]"]


def test_seeded_knowledge_base_is_valid_and_searchable(tmp_path: Path):
    kb = Path(__file__).resolve().parents[1] / "knowledge_base"
    assert (kb / "device_macros.py").is_file()
    mgr = RoadbookV2Manager(kb_dir=kb, traces_dir=tmp_path / "traces_noop")

    bundle = mgr.load_all_macros()
    assert len(bundle["device_sources"]) == 1
    assert "android_settings" in bundle["app_namespaces"]
    assert "settings" in bundle["app_namespaces"]["android_settings"]["aliases"]

    # Android Settings search hits wireless_debugging & search_setting macro
    q_set = mgr.query_roadbook("设置", goal="查无线adb调试端口和配对码", use_decision_rerank=False)
    assert q_set["pages"][0]["id"] == "wireless_debugging"
    assert "def search_setting(query):" in q_set["macros_source"]
