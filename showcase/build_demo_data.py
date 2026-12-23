#!/usr/bin/env python3
"""Export curated Pixel 8a official-app demos from toco.db + transcripts into showcase/demo_data.json."""
from __future__ import annotations

import ast
import datetime
import json
import re
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SHOWCASE_DIR = Path(__file__).resolve().parent
DB_PATH = REPO_ROOT / "data" / "toco.db"
REC_DIR = REPO_ROOT / "data" / "recordings" / "official_10_demos"
BRAIN_DIR = Path.home() / ".gemini" / "antigravity" / "brain"

# Curated official-app demos (ordered for best showcase flow)
CURATED_DEMOS: list[dict[str, Any]] = [
    {
        "id": "t06",
        "tab_label": "计算器科学验算",
        "tab_label_en": "Calculator",
        "badge": "52步 · -83%",
        "badge_en": "52 · -83%",
        "title": "Google 计算器 · 科学面板连续验算与历史核对",
        "title_en": "Google Calculator · Scientific Panel Calculations & History Verification",
        "subtitle": "模型看清一次按键布局后直接构造坐标字典与连击函数，用 4 段 Python 剧本完成 52 步真机按键、Decision 视觉角度制校验与历史记录核对。",
        "subtitle_en": "After inspecting the keypad layout once, the LLM constructs a coordinate dictionary and batch key-press helper, completing 52 physical key taps, a Decision-model DEG-mode check, and history verification across 4 Python scripts.",
        "prompt": "打开系统计算器展开科学面板，依次真正按键计算 (128+372)×45÷15、√(14400)+2^10、sin(30°)×250+ln(e^4)（确认角度 DEG 模式），最后打开历史记录核对全部 3 题。",
        "prompt_en": "Open the system Calculator, expand the scientific panel, physically tap to compute (128+372)×45÷15, √(14400)+2^10, and sin(30°)×250+ln(e^4) (verifying DEG angle mode), then open History to verify all 3 results.",
        "cid": "d3a40a2d-ba4b-41a3-8469-b56fc814867e",
        "mp4": "t06_calculator_scientific.mp4",
        "highlights": [
            "模型自创 KEYS 字典 + press_seq() 批量按键",
            "纯执行仅 1.39s/步，主模型全程仅看 9 张图",
            "脚本内调用 decision_ask() 复核角度/弧度模式",
        ],
        "highlights_en": [
            "LLM authored a KEYS coordinate map + press_seq() batch helper",
            "1.39s/action pure execution; only 9 images viewed by main LLM",
            "In-script decision_ask() verifies DEG vs. RAD angle mode",
        ],
        "script_summaries_en": [
            "Open system Calculator and capture initial layout snapshot",
            "Tap Expression #1, capture result, clear, and probe √() input syntax",
            "Tap Expression #2, clear, and enter sin(30) to verify DEG mode & parentheses",
            "Complete Expression #3, capture result, and open History to verify all 3 answers",
        ],
    },
    {
        "id": "t09",
        "tab_label": "Files 一镜到底",
        "tab_label_en": "Files Audit",
        "badge": "单脚本 · -73%",
        "badge_en": "1 script · -73%",
        "title": "Files by Google · 单脚本完成双页无损长截屏与存储盘点",
        "title_en": "Files by Google · Single-Script Dual-Page Lossless Longshot & Storage Audit",
        "subtitle": "整场任务仅用 1 段 81 行 Python 剧本一镜到底：内置权限弹窗守卫、双段 slow_stitch 无损长截屏、离线 0 元 OCR 与结构化 emit 上报。",
        "subtitle_en": "Completed end-to-end in a single 81-line Python script: permission-dialog guard, two lossless slow-scroll longshots, $0 local OCR, and structured emit() reporting.",
        "prompt": "只读盘点文件极客（Files by Google）首页分类存储统计与「清理」页全部清理建议，严禁执行删除操作。",
        "prompt_en": "Read-only audit of Files by Google home storage categories and all cleanup suggestions on the Clean tab; strictly no deletions.",
        "cid": "19d9008e-affd-430b-982c-ea34521a0dde",
        "mp4": "t09_files_storage_audit.mp4",
        "highlights": [
            "1/1 单脚本 15 步全自动执行完毕",
            "双段 longshot 无损竖拼 + 本地 OCR 提取",
            "主模型全程仅看 4 张关键证据图，Decision 费用 $0.0011",
        ],
        "highlights_en": [
            "1/1 single script runs all 15 physical actions end-to-end",
            "Dual lossless vertical longshots + local $0 OCR extraction",
            "Only 4 key evidence images viewed; Decision API cost $0.0011",
        ],
        "script_summaries_en": [
            "Open Files by Google and collect Home storage breakdown plus all Clean suggestions",
        ],
    },
    {
        "id": "t10",
        "tab_label": "Play 数据安全",
        "tab_label_en": "Play Safety",
        "badge": "51步 · -88%",
        "badge_en": "51 · -88%",
        "title": "Google Play · VLC vs Firefox 隐私与数据安全深度对比",
        "title_en": "Google Play · VLC vs. Firefox Privacy & Data Safety Deep Comparison",
        "subtitle": "跨越 2 款应用的「关于此应用」与「数据安全」4 个长页面，途中真实呈现定位未命中时 Fail-Fast 刹车交权与模型自我纠偏恢复。",
        "subtitle_en": "Traverses 4 long pages (About this app & Data safety) across two apps, authentically demonstrating Fail-Fast escalation on a missed target and seamless LLM self-recovery.",
        "prompt": "在 Google Play 搜索 VLC for Android 与 Firefox，分别采集「关于此应用」与「数据安全」完整声明并横向对比。",
        "prompt_en": "Search VLC for Android and Firefox on Google Play, capture full 'About this app' and 'Data safety' disclosures for both, and compare them side by side.",
        "cid": "0d2e9bee-4cef-413d-beb0-a6687e8484b4",
        "mp4": "t10_play_data_safety_compare.mp4",
        "highlights": [
            "51 步真机动作仅看 6 张图，省图率高达 88.2%",
            "4 次无损长截屏采集完整隐私政策条款",
            "真实展示 escalate 刹车交权与模型自动接续",
        ],
        "highlights_en": [
            "51 actions with only 6 images viewed (88.2% image reduction)",
            "4 lossless longshots capture complete privacy disclosures",
            "Real Fail-Fast escalate() handover and automatic LLM recovery",
        ],
        "script_summaries_en": [
            "Open Play Store, search VLC for Android, and collect About & Data Safety",
            "Enter VLC detail page and longshot full About this app & Data safety pages",
            "Search Firefox (Mozilla) on Play Store and collect About & Data Safety",
            "Enter Firefox detail page and longshot full About this app & Data safety pages",
        ],
    },
    {
        "id": "t01",
        "tab_label": "Play 应用横评",
        "tab_label_en": "Play Survey",
        "badge": "48步 · 6/6",
        "badge_en": "48 · 6/6",
        "title": "Google Play · 4 款 Markdown 笔记应用端到端采集横评",
        "title_en": "Google Play · End-to-End Comparison of 4 Markdown Note Apps",
        "subtitle": "自动搜索、翻页遍历、分别进入 Obsidian / Simple Markdown / Open Note / Zettel Notes 详情页与「关于此应用」采集版本与评分信息。",
        "subtitle_en": "Searches, scrolls results, and visits detail + 'About this app' pages for Obsidian, Simple Markdown, Open Note, and Zettel Notes to collect ratings, sizes, and update dates.",
        "prompt": "在 Google Play 搜索 Markdown 笔记，筛选并逐一进入 4 款代表性应用详情页及「关于此应用」，汇总评分、体积与更新日期。",
        "prompt_en": "Search Markdown note apps on Google Play, inspect 4 representative apps' detail & 'About this app' pages, and summarize ratings, download sizes, and update dates.",
        "cid": "4a788d38-043c-4638-a0f0-ab2ab922d289",
        "mp4": "t01_play_markdown_compare.mp4",
        "highlights": [
            "6/6 脚本全部一次成功，零异常中断",
            "模型在沙盒内自定义 scroll_to_top() 导航辅助函数",
            "48 步真机动作主模型仅看 13 张图（省图 72.9%）",
        ],
        "highlights_en": [
            "6/6 scripts succeeded on first try with zero escalations",
            "LLM defined a reusable scroll_to_top() navigation helper in sandbox",
            "48 actions with only 13 images viewed (72.9% image reduction)",
        ],
        "script_summaries_en": [
            "Open Google Play Store and inspect current screen state",
            "Tap Search tab, query 'Markdown notes', and capture first two result pages",
            "Scroll down to browse additional Markdown note search results",
            "Inspect Obsidian detail & About this app pages, then return to results",
            "Batch-collect Simple Markdown, Open Note & Zettel Notes detail and About pages",
        ],
    },
]

# Single global primitive dictionary -> automatic zero-annotation ZH & EN glosses + badge category
PRIMITIVE_META: dict[str, tuple[str, str, str]] = {
    "macros.open_app": ("macro", "调用透明宏启动或切换目标 App", "Launch or switch target app via glass-box macro"),
    "macros.back_until": ("macro", "循环返回直至回到目标锚点页面", "Press Back repeatedly until anchor screen appears"),
    "tap": ("touch", "定位并点击屏幕目标控件", "Locate and tap target UI control"),
    "double_tap": ("touch", "定位并双击目标控件", "Locate and double-tap target control"),
    "long_press": ("touch", "定位并长按目标控件", "Locate and long-press target control"),
    "swipe": ("touch", "滑动屏幕浏览或翻页", "Swipe screen to scroll or browse"),
    "drag": ("touch", "按住拖拽控件到目标位置", "Press and drag control to target position"),
    "pinch": ("touch", "双指缩放当前视图", "Pinch-zoom current view"),
    "type_text": ("touch", "纯触控写剪贴板并点键盘建议胶囊输入文本", "Pure-touch text entry via clipboard + keyboard suggestion pill"),
    "press_key": ("touch", "按下系统导航或物理按键", "Press system navigation or hardware key"),
    "wait": ("touch", "显式等待界面动画或页面加载稳定", "Wait for UI transition or page load to settle"),
    "see": ("guard", "检查当前屏幕是否满足文本或视觉条件", "Check whether screen satisfies text or visual condition"),
    "assert_see": ("guard", "前置强断言检查，不满足立即刹车交权", "Precondition assertion; Fail-Fast if unmet"),
    "wait_until": ("guard", "轮询等待直至屏幕条件成立", "Poll until screen condition becomes true"),
    "foreground_app": ("guard", "查询当前前台应用状态", "Query current foreground app state"),
    "escalate": ("guard", "主动刹车并将现场画面交回主模型", "Pause execution and hand live screen back to main LLM"),
    "guard": ("guard", "开启免费搭便车异常弹窗与安全红线守卫", "Enable zero-extra-call popup & safety sentinel"),
    "snapshot": ("camera", "显式抓拍高清关键帧并注册证据标签", "Capture HD keyframe and register evidence tag"),
    "longshot": ("camera", "开启无损长截屏上下文并自动竖拼", "Start lossless slow-scroll vertical longshot context"),
    "longshot_start": ("camera", "开始采集长截屏原始帧序列", "Start capturing raw frames for longshot"),
    "longshot_end": ("camera", "结束长截屏并无损竖向拼接", "Finish longshot and stitch frames losslessly"),
    "ocr_text": ("ocr", "调用本地 0 元 OCR 提取当前画面去重段落", "Run local $0 OCR to extract deduplicated paragraphs"),
    "extract_items": ("ocr", "OCR + Decision 切分列表卡片并估算点击坐标", "Cluster list cards via OCR + Decision and estimate tap coords"),
    "decision_filter": ("decision", "Decision 模型 1-Shot 批量筛选条目列表", "1-shot batch-filter candidate items via Decision model"),
    "decision_pick_images": ("decision", "Decision 模型并行挑出最关键证据图并拼九宫格", "Select key evidence frames in parallel and build grid collage"),
    "decision_ask": ("decision", "向 Decision 轻量视觉模型提是非判断问题", "Ask lightweight visual Decision model a yes/no question"),
    "decision_choose": ("decision", "向 Decision 轻量视觉模型做多选分类", "Ask lightweight visual Decision model a multiple-choice question"),
    "distill": ("decision", "多态原文提纯，过滤杂讯保留主题相关原文", "Distill topic-relevant verbatim lines and strip UI noise"),
    "emit": ("emit", "实时落盘一条结构化结果，断点不丢", "Persist one structured record incrementally"),
    "observe": ("camera", "只读获取当前手机最新高清截图与前台状态", "Read-only capture of latest live HD screenshot"),
}


def _probe_duration(mp4_path: Path) -> float:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(mp4_path),
        ]
    ).decode().strip()
    return float(out)


def _iso_to_ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _truncate(s: str, limit: int = 56) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _trim_literal(raw: str, limit: int = 34) -> str:
    if len(raw) <= limit:
        return raw
    if raw[0] in ("'", '"') and raw[-1] == raw[0]:
        q = raw[0]
        return raw[: limit - 2] + "…" + q
    return raw[: limit - 1] + "…"


def _call_name(node: ast.Call) -> str:
    fn = node.func
    if isinstance(fn, ast.Name):
        return fn.id
    if isinstance(fn, ast.Attribute):
        parts = [fn.attr]
        cur = fn.value
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _format_call_compact(name: str, node: ast.Call) -> str:
    parts: list[str] = []
    for arg in node.args[:2]:
        parts.append(_trim_literal(ast.unparse(arg), 32))
    if len(node.args) > 2:
        parts.append("…")
    for kw in node.keywords[:2]:
        if kw.arg is None:
            continue
        if kw.arg in ("wait", "max_backs", "interval_ms", "on_miss") and len(parts) >= 2:
            continue
        val = _trim_literal(ast.unparse(kw.value), 30)
        parts.append(f"{kw.arg}={val}")
    return f"{name}({', '.join(parts)})"


def _gloss_for_call(name: str, node: ast.Call | None = None, args_dict: dict[str, Any] | None = None) -> tuple[str, str, str]:
    if name in PRIMITIVE_META:
        kind, base_zh, base_en = PRIMITIVE_META[name]
    elif name.startswith("macros."):
        kind, base_zh, base_en = ("macro", f"执行透明宏 {name}", f"Run glass-box macro {name}")
    else:
        kind, base_zh, base_en = ("helper", f"执行自定义函数 {name}()", f"Run custom helper {name}()")

    hint = ""
    if node is not None:
        for kw in node.keywords:
            if kw.arg in ("exact_text", "condition", "question", "topic", "app_name", "direction"):
                try:
                    v = ast.literal_eval(kw.value)
                    if isinstance(v, str) and v.strip():
                        hint = _truncate(v, 28)
                        break
                except Exception:
                    pass
        if not hint and node.args:
            try:
                v = ast.literal_eval(node.args[0])
                if isinstance(v, str) and v.strip():
                    hint = _truncate(v, 28)
            except Exception:
                # e.g. press_seq(q1_seq) -> show variable name
                raw_a0 = ast.unparse(node.args[0])
                if len(raw_a0) <= 24:
                    hint = raw_a0
    elif args_dict:
        for k in ("ocr_text", "text", "visual_appearance", "direction"):
            if args_dict.get(k):
                hint = _truncate(str(args_dict[k]), 28)
                break
        if not hint and "x" in args_dict and "y" in args_dict:
            hint = f"[{args_dict['x']}, {args_dict['y']}]"

    if hint:
        if name == "tap":
            return kind, f"点击「{hint}」", f'Tap "{hint}"'
        if name == "type_text":
            return kind, f"纯触控输入「{hint}」", f'Pure-touch type "{hint}"'
        if name == "swipe":
            dir_zh = {"up": "上滑浏览下方", "down": "下滑回到上方", "left": "左滑切换", "right": "右滑切换"}
            dir_en = {"up": "Swipe up to scroll down", "down": "Swipe down to scroll up", "left": "Swipe left", "right": "Swipe right"}
            return kind, dir_zh.get(hint, f"滑动屏幕（{hint}）"), dir_en.get(hint, f"Swipe ({hint})")
        if name == "macros.open_app":
            return kind, f"透明宏启动「{hint}」", f'Open app "{hint}" via macro'
        if name == "macros.back_until":
            return kind, f"循环返回直至「{hint}」", f'Back until "{hint}"'
        if name == "snapshot":
            return kind, f"抓拍关键帧 `{hint}`", f"Capture keyframe `{hint}`"
        if name == "longshot":
            return kind, f"无损长截屏 `{hint}`", f"Lossless longshot `{hint}`"
        if name == "see":
            return kind, f"屏幕检查：{hint}", f"Check screen: {hint}"
        if name == "decision_ask":
            return kind, f"Decision 视觉判断：{hint}", f"Decision visual check: {hint}"
        if name == "press_key":
            return kind, f"按系统键 {hint}", f"Press system key {hint}"
        if name == "distill":
            return kind, f"提纯主题「{hint}」原文", f'Distill text for "{hint}"'
        return kind, f"{base_zh}（{hint}）", f"{base_en} ({hint})"
    return kind, base_zh, base_en


def _is_defensive_guard_if(st: ast.If) -> bool:
    """Detect defensive guard branches like `if see(popup): ...` or `if not found: escalate(...)`."""
    test_src = ast.unparse(st.test)
    body_src = "\n".join(ast.unparse(b) for b in st.body)
    if "escalate(" in body_src:
        return True
    if any(k in test_src for k in ("权限", "弹窗", "foreground_app", "not found", "not opened", "not entered")):
        return True
    return False


def _extract_script_steps(code: str, script_ok: bool = True) -> list[dict[str, Any]]:
    """Extract a clean, readable vertical sequence of main-path primitive calls from a Python script."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    helper_defs: set[str] = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    steps: list[dict[str, Any]] = []
    seen_line_calls: set[tuple[int, str]] = set()

    def _add_call(c: ast.Call, fallback_line: int, loop_hint: str | None = None, prefix: str = "") -> None:
        cname = _call_name(c)
        if cname in ("wait", "foreground_app"):
            return
        if script_ok and cname == "escalate":
            return
        lineno = getattr(c, "lineno", fallback_line)
        key = (lineno, cname)
        if key in seen_line_calls:
            return
        seen_line_calls.add(key)
        compact = prefix + _format_call_compact(cname, c)
        if loop_hint and cname in ("swipe", "tap", "snapshot", "ocr_text"):
            compact = f"{compact}  [{loop_hint}]"
        kind, zh, en = _gloss_for_call(cname, c)
        if prefix:
            zh = f"条件守卫 · {zh}"
            en = f"Guard · {en}"
        if loop_hint and cname in ("swipe", "tap", "snapshot", "ocr_text"):
            zh = f"{zh}（{loop_hint}）"
            en = f"{en} ({loop_hint})"
        weight = 1.0
        if cname == "macros.open_app":
            weight = 2.4
        elif cname in ("type_text", "macros.back_until"):
            weight = 1.8
        elif cname in helper_defs:
            weight = 2.6
        elif loop_hint:
            weight = 2.0
        elif cname in ("emit", "snapshot", "ocr_text"):
            weight = 0.65
        steps.append({
            "line": lineno,
            "call": compact,
            "full_call": ast.unparse(c),
            "kind": kind,
            "zh": zh,
            "en": en,
            "weight": weight,
        })

    def _visit_block(stmts: list[ast.stmt], loop_hint: str | None = None, depth: int = 0) -> None:
        for st in stmts:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(st, ast.With):
                for item in st.items:
                    if isinstance(item.context_expr, ast.Call):
                        cname = _call_name(item.context_expr)
                        if cname in ("longshot", "guard"):
                            call_str = "with " + _format_call_compact(cname, item.context_expr) + ":"
                            kind, zh, en = _gloss_for_call(cname, item.context_expr)
                            steps.append({
                                "line": st.lineno,
                                "call": call_str,
                                "full_call": ast.unparse(item.context_expr),
                                "kind": kind,
                                "zh": zh,
                                "en": en,
                                "weight": 1.6 if cname == "longshot" else 0.5,
                            })
                _visit_block(st.body, loop_hint=loop_hint, depth=depth + 1)
                continue
            if isinstance(st, ast.For):
                iter_src = ast.unparse(st.iter)
                sub_hint = None
                m = re.match(r"range\((\d+)\)", iter_src)
                if m:
                    sub_hint = f"×{m.group(1)}"
                _visit_block(st.body, loop_hint=sub_hint, depth=depth + 1)
                continue
            if isinstance(st, ast.If):
                # Record a single clean check line for defensive guard blocks without expanding untaken fallback paths
                if _is_defensive_guard_if(st):
                    test_calls = [
                        sub for sub in ast.walk(st.test)
                        if isinstance(sub, ast.Call) and _call_name(sub) in ("see", "decision_ask", "decision_choose")
                    ]
                    if test_calls:
                        _add_call(test_calls[0], st.lineno, prefix="if ")
                    continue
                # Non-defensive conditional: record condition check if visual, then visit body (skip redundant else fallback spam when depth > 0)
                for sub in ast.walk(st.test):
                    if isinstance(sub, ast.Call) and _call_name(sub) in ("see", "decision_ask", "decision_choose"):
                        _add_call(sub, st.lineno, prefix="if ")
                        break
                _visit_block(st.body, loop_hint=loop_hint, depth=depth + 1)
                if depth == 0 and st.orelse:
                    # Only visit top-level else if it doesn't just escalate
                    else_src = "\n".join(ast.unparse(b) for b in st.orelse)
                    if "escalate(" not in else_src:
                        _visit_block(st.orelse, loop_hint=loop_hint, depth=depth + 1)
                continue
            if isinstance(st, ast.Try):
                _visit_block(st.body, loop_hint=loop_hint, depth=depth + 1)
                continue

            found_calls: list[ast.Call] = []
            for sub in ast.walk(st):
                if isinstance(sub, ast.Call):
                    cname = _call_name(sub)
                    if cname in PRIMITIVE_META or cname.startswith("macros.") or cname in helper_defs:
                        found_calls.append(sub)
            found_calls.sort(key=lambda c: (getattr(c, "lineno", st.lineno), getattr(c, "col_offset", 0)))
            for c in found_calls:
                _add_call(c, st.lineno, loop_hint=loop_hint)

    _visit_block(tree.body)
    return steps


def _parse_transcript_demo(demo_cfg: dict[str, Any], conn: sqlite3.Connection) -> dict[str, Any]:
    cid = demo_cfg["cid"]
    mp4_name = demo_cfg["mp4"]
    mp4_path = REC_DIR / mp4_name
    duration_s = _probe_duration(mp4_path)

    tf = BRAIN_DIR / cid / ".system_generated/logs/transcript_full.jsonl"
    if not tf.exists():
        tf = BRAIN_DIR / cid / ".system_generated/logs/transcript.jsonl"

    records: list[dict[str, Any]] = []
    with tf.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                records.append(json.loads(line))

    dec = json.JSONDecoder()
    images_read = 0
    # Collect MCP calls in strict order + separate MCP JSON responses in strict order (immune to parallel read_file interleaving!)
    mcp_calls_sent: list[dict[str, Any]] = []
    mcp_results_recv: list[dict[str, Any]] = []

    action_tools = {"run_script", "tap", "swipe", "type_text", "press_key", "long_press", "observe"}

    for rec in records:
        rtype = rec.get("type")
        if rtype == "PLANNER_RESPONSE":
            for tc in (rec.get("tool_calls") or []):
                if tc.get("name") == "call_mcp_tool":
                    targs = tc.get("args") or {}
                    mcp_tool = targs.get("ToolName")
                    if mcp_tool in action_tools:
                        mcp_calls_sent.append({
                            "tool": mcp_tool,
                            "args": targs.get("Arguments") or {},
                            "plan_ts": _iso_to_ts(rec.get("created_at")),
                        })
        elif rtype == "GENERIC":
            txt = str(rec.get("content") or "")
            if "Showing binary file of type image/" in txt:
                images_read += 1
            elif "{" in txt and '"tool":' in txt:
                try:
                    payload, _ = dec.raw_decode(txt, txt.index("{"))
                    if payload.get("tool") in action_tools:
                        mcp_results_recv.append({
                            "tool": payload.get("tool"),
                            "payload": payload,
                            "run_id": payload.get("run_id") or (payload.get("data") or {}).get("run_id"),
                            "result_ts": _iso_to_ts(rec.get("created_at")),
                        })
                except Exception:
                    pass

    # Query toco.db directly for all tool run_records inside this task's exact transcript window (never affected by JSON truncation)
    ts_list = [_iso_to_ts(r.get("created_at")) for r in records if r.get("created_at")]
    t_first_iso = datetime.datetime.fromtimestamp(min(ts_list) - 5, datetime.timezone.utc).isoformat()
    t_last_iso = datetime.datetime.fromtimestamp(max(ts_list) + 15, datetime.timezone.utc).isoformat()

    cur = conn.cursor()
    db_rows = cur.execute(
        """
        SELECT run_id, name, status, started_at, ended_at, duration_ms, output_json
        FROM run_records
        WHERE session_id='sess_e3d744bb1a52' AND kind='tool'
          AND started_at >= ? AND started_at <= ?
        ORDER BY started_at ASC
        """,
        (t_first_iso, t_last_iso),
    ).fetchall()
    db_by_tool: dict[str, list[tuple[Any, ...]]] = {}
    for row in db_rows:
        db_by_tool.setdefault(row[1], []).append(row)

    # Also keep parsed transcript payloads for snapshots/detail/failed_at when available
    recv_by_tool: dict[str, list[dict[str, Any]]] = {}
    for r in mcp_results_recv:
        recv_by_tool.setdefault(r["tool"], []).append(r)

    total_actions = 0
    total_decision_calls = 0
    total_cost_usd = 0.0
    total_exec_ms = 0.0

    enriched: list[dict[str, Any]] = []
    for sent in mcp_calls_sent:
        tname = sent["tool"]
        db_q = db_by_tool.get(tname) or []
        db_row = db_q.pop(0) if db_q else None
        rec_q = recv_by_tool.get(tname) or []
        recv = rec_q.pop(0) if rec_q else {"payload": {}, "run_id": None, "result_ts": sent["plan_ts"]}
        payload = recv["payload"]
        data = payload.get("data") or {}

        run_id = db_row[0] if db_row else recv["run_id"]
        started_ts = _iso_to_ts(db_row[3]) if db_row else (sent["plan_ts"] or recv["result_ts"] or 0.0)
        ended_ts = _iso_to_ts(db_row[4]) if db_row else None
        dur_ms = float(db_row[5] or 0.0) if db_row else float(data.get("duration_ms") or 0.0)
        status = (db_row[2] if db_row else None) or str(data.get("status") or payload.get("status") or "ok")
        db_out: dict[str, Any] = {}
        if db_row and db_row[6]:
            try:
                db_out = json.loads(db_row[6])
            except Exception:
                db_out = {}

        d_calls = 0
        d_cost = 0.0
        if run_id:
            mc = cur.execute(
                "SELECT COUNT(*), COALESCE(SUM(cost_usd), 0.0) FROM model_calls WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if mc:
                d_calls = int(mc[0] or 0)
                d_cost = float(mc[1] or 0.0)

        if started_ts is None:
            started_ts = sent["plan_ts"] or 0.0
        if ended_ts is None:
            ended_ts = started_ts + max(1.0, dur_ms / 1000.0)

        if tname == "run_script":
            acts = int(db_out.get("actions_done") if db_out.get("actions_done") is not None else (data.get("actions_done") or 0))
            if d_calls == 0:
                d_calls = int(db_out.get("decision_calls") or 0)
            # Backfill failed_at & reason from db_out if transcript JSON was truncated
            if not data.get("failed_at") and db_out.get("failed_at"):
                data["failed_at"] = db_out["failed_at"]
            if not data.get("reason") and db_out.get("reason"):
                data["reason"] = db_out["reason"]
        elif tname == "observe":
            acts = 0
        else:
            acts = 1

        total_actions += acts
        total_decision_calls += d_calls
        total_cost_usd += d_cost
        total_exec_ms += dur_ms

        enriched.append({
            "tool": tname,
            "args": sent["args"],
            "payload": {"data": data, "status": status},
            "run_id": run_id,
            "started_ts": started_ts,
            "ended_ts": ended_ts,
            "duration_ms": dur_ms,
            "status": status,
            "actions_done": acts,
            "decision_calls": d_calls,
            "cost_usd": d_cost,
        })

    # Exact piecewise mapping onto CFR 30fps edited video (via showcase/videos/timeline_maps.json)
    tmaps_path = SHOWCASE_DIR / "videos" / "timeline_maps.json"
    tmap = json.loads(tmaps_path.read_text(encoding="utf-8")).get(demo_cfg["id"]) if tmaps_path.exists() else None
    first_ts = enriched[0]["started_ts"] if enriched else 0.0

    def _map_raw_t(raw_t: float) -> float:
        if not tmap:
            return max(0.0, min(duration_s, raw_t))
        segs = tmap["segments"]
        if raw_t <= segs[0]["raw_start"]:
            return 0.0
        for seg in segs:
            if seg["raw_start"] <= raw_t <= seg["raw_end"]:
                if seg["kind"] == "active":
                    return round(seg["out_start"] + (raw_t - seg["raw_start"]), 2)
                frac = (raw_t - seg["raw_start"]) / max(0.01, seg["raw_end"] - seg["raw_start"])
                return round(seg["out_start"] + frac * (seg["out_end"] - seg["out_start"]), 2)
        return round(float(tmap["duration_s"]), 2)

    out_duration_s = float(tmap["duration_s"]) if tmap else round(duration_s, 2)
    video_url = f"./{tmap['video_file']}" if tmap else f"../data/recordings/official_10_demos/{mp4_name}"
    db_off = float(tmap["db_to_raw_offset_s"]) if tmap else 1.5
    max_raw_t = float(tmap["segments"][-1]["raw_end"]) if tmap else duration_s
    thinking_cuts = [
        {
            "out_start": round(seg["out_start"], 2),
            "out_end": round(seg["out_end"], 2),
            "raw_gap_s": round(seg["raw_gap_s"], 1),
        }
        for seg in (tmap["segments"] if tmap else [])
        if seg["kind"] == "thinking_cut"
    ]

    pkg_arg_re = re.compile(r",\s*package\s*=\s*(['\"])[^'\"]*\1")

    scripts: list[dict[str, Any]] = []
    flat_steps: list[dict[str, Any]] = []
    step_counter = 0

    for ev in enriched:
        raw_start = db_off + (ev["started_ts"] - first_ts)
        raw_end = db_off + (ev["ended_ts"] - first_ts)
        # Drop events that happened after the screen recording already ended
        if raw_start >= max_raw_t - 0.25:
            continue
        t_start = _map_raw_t(raw_start)
        t_end = _map_raw_t(min(raw_end, max_raw_t))
        if t_end <= t_start:
            t_end = round(min(out_duration_s, t_start + 1.0), 2)

        if ev["tool"] == "run_script":
            code = pkg_arg_re.sub("", str(ev["args"].get("code") or "").rstrip())
            summary = str(ev["args"].get("summary") or f"Script #{len(scripts) + 1}")
            script_idx = len(scripts)
            en_sums = demo_cfg.get("script_summaries_en") or []
            summary_en = en_sums[script_idx] if script_idx < len(en_sums) else f"Script #{script_idx + 1}"
            data = ev["payload"].get("data") or {}
            reason = str(data.get("reason") or "")
            detail = str(data.get("detail") or "")
            is_ok = ev["status"] == "ok"

            scripts.append({
                "index": script_idx,
                "label": f"Script #{script_idx + 1}",
                "summary": summary,
                "summary_en": summary_en,
                "code": code,
                "lines_count": len(code.splitlines()),
                "t_start": t_start,
                "t_end": t_end,
                "duration_s": round(ev["duration_ms"] / 1000.0, 1),
                "status": ev["status"],
                "reason": reason,
                "detail": detail[:160],
                "actions_done": ev["actions_done"],
                "decision_calls": ev["decision_calls"],
                "cost_usd": round(ev["cost_usd"], 5),
                "snapshots": list((data.get("snapshots") or {}).keys()),
                "emitted_count": len(data.get("emitted") or []),
            })

            parsed_steps = _extract_script_steps(code, script_ok=is_ok)
            if not parsed_steps:
                parsed_steps = [{
                    "line": 1,
                    "call": f"run_script({summary})",
                    "full_call": summary,
                    "kind": "macro",
                    "zh": summary,
                    "en": summary_en,
                    "weight": 1.0,
                }]

            # If escalated partway through, trim steps beyond the failed line when known
            failed_at = data.get("failed_at") or {}
            fail_line = failed_at.get("line") if isinstance(failed_at, dict) else None
            if not is_ok and isinstance(fail_line, int):
                parsed_steps = [ps for ps in parsed_steps if (ps["line"] or 0) <= fail_line]

            total_w = sum(s["weight"] for s in parsed_steps) or 1.0
            span = max(0.8, t_end - t_start)
            acc_w = 0.0
            for ps in parsed_steps:
                step_counter += 1
                st_t = round(t_start + (acc_w / total_w) * span, 2)
                acc_w += ps["weight"]
                st_end = round(t_start + (acc_w / total_w) * span, 2)
                flat_steps.append({
                    "id": step_counter,
                    "t": st_t,
                    "t_end": st_end,
                    "script_idx": script_idx,
                    "line": ps["line"],
                    "call": ps["call"],
                    "full_call": ps["full_call"],
                    "kind": ps["kind"],
                    "zh": ps["zh"],
                    "en": ps["en"],
                    "status": "ok",
                })
            if not is_ok:
                step_counter += 1
                flat_steps.append({
                    "id": step_counter,
                    "t": round(max(t_start, t_end - 0.5), 2),
                    "t_end": t_end,
                    "script_idx": script_idx,
                    "line": fail_line if isinstance(fail_line, int) else None,
                    "call": f"escalate(reason={reason!r})" if reason else "escalate()",
                    "full_call": detail or reason,
                    "kind": "escalate",
                    "zh": f"触发安全刹车交权，主模型接管纠偏（{reason or ev['status']}）",
                    "en": f"Fail-Fast escalate to main LLM for recovery ({reason or ev['status']})",
                    "status": "escalate",
                })
        else:
            tname = ev["tool"]
            args = ev["args"]
            arg_preview = ", ".join(
                f"{k}={json.dumps(v, ensure_ascii=False)}"
                for k, v in list(args.items())[:4]
                if v is not None
            )
            call_str = f"{tname}({arg_preview})"
            kind, zh, en = _gloss_for_call(tname, None, args)
            step_counter += 1
            ref_script = max(0, len(scripts) - 1) if scripts else 0
            flat_steps.append({
                "id": step_counter,
                "t": t_start,
                "t_end": t_end,
                "script_idx": ref_script,
                "line": None,
                "call": call_str,
                "full_call": call_str,
                "kind": kind,
                "zh": f"[单步直控] {zh}",
                "en": f"[Direct] {en}",
                "status": ev["status"],
                "direct_tool": True,
            })

    saved_pct = round((1.0 - images_read / total_actions) * 100.0, 1) if total_actions > 0 else 0.0
    ok_scripts = sum(1 for s in scripts if s["status"] == "ok")

    return {
        "id": demo_cfg["id"],
        "tab_label": demo_cfg["tab_label"],
        "tab_label_en": demo_cfg["tab_label_en"],
        "badge": demo_cfg["badge"],
        "badge_en": demo_cfg["badge_en"],
        "title": demo_cfg["title"],
        "title_en": demo_cfg["title_en"],
        "subtitle": demo_cfg["subtitle"],
        "subtitle_en": demo_cfg["subtitle_en"],
        "prompt": demo_cfg["prompt"],
        "prompt_en": demo_cfg["prompt_en"],
        "highlights": demo_cfg["highlights"],
        "highlights_en": demo_cfg["highlights_en"],
        "video_url": video_url,
        "duration_s": round(out_duration_s, 2),
        "thinking_cuts": thinking_cuts,
        "metrics": {
            "actions_total": total_actions,
            "images_read": images_read,
            "image_saved_pct": saved_pct,
            "scripts_ok": ok_scripts,
            "scripts_total": len(scripts),
            "decision_calls": total_decision_calls,
            "decision_cost_usd": round(total_cost_usd, 5),
            "exec_s": round(total_exec_ms / 1000.0, 1),
            "sec_per_action": round((total_exec_ms / 1000.0) / total_actions, 2) if total_actions else 0.0,
        },
        "scripts": scripts,
        "steps": flat_steps,
    }


def main() -> None:
    conn = sqlite3.connect(str(DB_PATH))
    try:
        demos = [_parse_transcript_demo(cfg, conn) for cfg in CURATED_DEMOS]
    finally:
        conn.close()

    out = {
        "device": "Pixel 8a · 纯触控",
        "device_en": "Pixel 8a · Pure Touch",
        "engine_version": "Toco v5.3",
        "demos": demos,
    }
    out_path = SHOWCASE_DIR / "demo_data.json"
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {out_path} ({out_path.stat().st_size / 1024:.1f} KB)")
    for d in demos:
        m = d["metrics"]
        print(
            f"  [{d['id']}] {d['tab_label']:12s} | dur={d['duration_s']:5.1f}s | "
            f"scripts={m['scripts_ok']}/{m['scripts_total']} | steps={len(d['steps']):2d} | "
            f"acts={m['actions_total']:2d} | imgs={m['images_read']:2d} (-{m['image_saved_pct']}%) | "
            f"dec={m['decision_calls']:2d} (${m['decision_cost_usd']:.4f})"
        )


if __name__ == "__main__":
    main()
