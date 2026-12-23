"""Comprehensive regression suite for the Toco Lab v5.3 full audit fixes (Batches 1-4)."""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from PIL import Image, ImageDraw
import pytest

from tests.test_v3_orchestration import _FakeDriver, _StubDecisionClient, _choice, _noul
from toco.config import TocoSettings
from toco.core.supervision import SubtaskSupervisor
from toco.core.types import A3Spec, DeviceError, Locator
from toco.devices.adb.driver import AdbDriver
from toco.devices.base import DeviceGate
from toco.hosts.mcp_server import build_mcp_server
from toco.models.gateway import DecisionKeyPoolGateway
from toco.runtime.controller import TocoRuntime
from toco.storage.db import RunStore
from toco.storage.media import MediaStore
from toco.tools.direct_coord import locate_direct_coord
from toco.tools.extract_items import _blocks_to_paragraphs
from toco.tools.locate import Decision1LocatorBackend, LocatorRegistry, OcrLocatorBackend
from toco.tools.roadbook_v2 import (
    RoadbookV2Manager,
    _validate_macro_code_safety,
    inspect_macros_source,
    parse_frontmatter,
)
from toco.tools.script_sandbox import ScriptOrchestrator

REPO_ROOT = Path(__file__).resolve().parents[1]


def _img(color=(240, 240, 245), box=None, size=(360, 720)) -> Image.Image:
    im = Image.new("RGB", size, color)
    if box is not None:
        ImageDraw.Draw(im).rectangle(box, fill=(40, 120, 220))
    return im


def test_subtask_status_first_time_collage_report_idle_and_start_hijack(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "toco.db")
    media = MediaStore(tmp_path / "media")
    sup = SubtaskSupervisor(media=media, store=store)

    # report() when idle MUST fail cleanly
    with pytest.raises(ValueError):
        sup.report(summary="should fail when idle")

    st = sup.start(goal="test collage", checkpoint_every=10)
    tok = st["supervisor_token"]

    # Hijacking active subtask with start() without supervisor_token MUST be blocked!
    with pytest.raises(PermissionError):
        sup.start(goal="hijack attempt")
    with pytest.raises(PermissionError):
        sup.start(goal="hijack attempt", supervisor_token="wrong_tok")

    # Record 2 distinct steps so status() generates first-time collage without NameError
    im1 = _img((245, 245, 245), box=(20, 100, 180, 220))
    im2 = _img((230, 240, 250), box=(100, 300, 300, 480))
    im3 = _img((210, 230, 210), box=(40, 460, 280, 620))
    m1 = media.save_image(im1, tag="s1")[0]
    m2 = media.save_image(im2, tag="s2")[0]
    m3 = media.save_image(im3, tag="s3")[0]
    sup.record_step(tool="tap", args_brief="a", before_img=im1, after_img=im2, before_media_id=m1, after_media_id=m2, point_norm=[200.0, 300.0])
    sup.record_step(tool="tap", args_brief="b", before_img=im2, after_img=im3, before_media_id=m2, after_media_id=m3, point_norm=[500.0, 500.0])

    st_pkt = sup.get_status(ensure_collage=True)
    assert st_pkt["collage_media_id"] is not None
    assert media.get_path(st_pkt["collage_media_id"]).is_file()
    assert len(st_pkt["collage_tiles"]) >= 2

    # Legitimate restart with valid supervisor_token succeeds
    st2 = sup.start(goal="restarted", supervisor_token=tok)
    assert st2["subtask_id"] != st["subtask_id"]
    sup.finish()
    store.close()


def test_mcp_l2_backend_hard_guards_all_vectors(tmp_path: Path) -> None:
    frames = [_img((240, 240, 240), box=(20 + i * 30, 100 + i * 40, 160 + i * 30, 240 + i * 40)) for i in range(6)]
    drv = _FakeDriver(frames)
    client = _StubDecisionClient(
        lambda p, _: {
            "target_exist": _noul(0.96),
            "target_x": _choice("25", 0.95),
            "target_y": _choice("25", 0.95),
            "popup_present": _noul(0.01),
            "popup_kind": _choice("none", 0.99),
            "visible": _noul(0.95),
            "col": _choice("c3", 0.95),
            "row": _choice("r6", 0.95),
            "same_state": _noul(0.10),
        }
    )
    settings = TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "data", knowledge_base_dir=tmp_path / "kb")
    rt = TocoRuntime(settings, driver=drv, decision_client=client)
    server = build_mcp_server(rt)
    tools = {t.name: t.fn for t in server._tool_manager.list_tools()}

    try:
        # 1. Pure-touch press_key rejects keyboard keys ("enter", "delete")
        pk_bad = json.loads(tools["press_key"](key="enter")[0].text)
        assert pk_bad["ok"] is False and pk_bad["error_code"] == "forbidden_non_system_key"

        # Start active L2 subtask
        st = json.loads(tools["subtask_control"](action="start", goal="L2 security test", checkpoint_every=2)[0].text)
        tok = st["data"]["supervisor_token"]

        # 2. L2 cannot hijack start() without supervisor_token
        hijack = json.loads(tools["subtask_control"](action="start", goal="overwrite")[0].text)
        assert hijack["ok"] is False and hijack["error_code"] == "SUPERVISOR_TOKEN_REQUIRED"

        # 3. L2 single-step normalized coords are now ALLOWED (unlocked after flash-lite grounding bench)
        #    while checkpoint_every=2 still enforces supervision locks cleanly!
        r_tap = json.loads(tools["tap"](x=500, y=500, wait_after_s=0.0)[0].text)
        assert r_tap["ok"] is True
        r_sw = json.loads(tools["swipe"](start_x=500, start_y=700, end_x=500, end_y=300, wait_after_s=0.0)[0].text)
        assert r_sw["ok"] is True and r_sw["status"] == "checkpoint"

        # Checkpoint locked -> touch_down is blocked until L3 resumes with supervisor_token
        td_blk = json.loads(tools["touch_down"](visual_appearance="滑块")[0].text)
        assert td_blk["ok"] is False and td_blk["error_code"] == "SUBTASK_LOCKED"
        res_unlock = json.loads(tools["subtask_control"](action="resume", supervisor_token=tok)[0].text)
        assert res_unlock["ok"] is True

        # 4. L2 run_script forces operator profile (caps max_actions<=10 & blocks PIL/numpy), while allowing direct xy!
        rs_pil_blk = json.loads(
            tools["run_script"](
                code='import numpy as np\ntap(xy=[500, 500], wait="instant")',
                profile="full",
                max_actions=99,
                include_screenshot=False,
            )[0].text
        )
        assert rs_pil_blk["ok"] is False

        rs_xy_ok = json.loads(
            tools["run_script"](
                code='pt = [500, 500]\ntap(xy=pt, wait="instant")',
                profile="full",
                max_actions=99,
                include_screenshot=False,
            )[0].text
        )
        assert rs_xy_ok["ok"] is True

        # 5. L2 cannot call save_app_roadbook or add_user_tip without supervisor_token
        rb_blk = json.loads(tools["save_app_roadbook"](slug="x", index_body="# x")[0].text)
        assert rb_blk["ok"] is False and rb_blk["error_code"] == "L3_ONLY_FORBIDDEN"
        tip_blk = json.loads(tools["add_user_tip"](app="x", tip="t")[0].text)
        assert tip_blk["ok"] is False and tip_blk["error_code"] == "L3_ONLY_FORBIDDEN"

        tools["subtask_control"](action="finish", supervisor_token=tok)
    finally:
        rt.close()


def test_ocr_locator_backend_and_transparent_vision_fallback() -> None:
    blocks = [
        {"text": "©隐私", "x0": 0.10, "y0": 0.30, "x1": 0.30, "y1": 0.34, "conf": 0.99},
        {"text": "重名按钮", "x0": 0.10, "y0": 0.50, "x1": 0.30, "y1": 0.54, "conf": 0.99},
        {"text": "重名按钮", "x0": 0.60, "y0": 0.50, "x1": 0.80, "y1": 0.54, "conf": 0.99},
    ]

    def fake_ocr(paths: list[str]):
        return ([{"path": paths[0], "width": 1000, "height": 2000, "blocks": blocks}], 5.0)

    vision_client = _StubDecisionClient(
        lambda p, _: {
            "visible": _noul(0.95),
            "col": _choice("c2", 0.95),
            "row": _choice("r6", 0.95),
        }
    )
    reg = LocatorRegistry(
        Decision1LocatorBackend(vision_client, model="gemini-decision-2"),
        ocr_backend=OcrLocatorBackend(ocr_runner=fake_ocr),
    )
    img = _img(size=(1000, 2000))

    # 1. Stripped 1-char icon prefix ("©隐私" matches "隐私") succeeds with 0 cloud calls!
    r1 = reg.locate(img, Locator(kind="ocr", ocr_text="隐私"))
    assert r1.found is True and r1.backend == "local_ocr" and r1.api_calls == 0
    assert abs(r1.point_norm[0] - 200.0) <= 2.0

    # 2. Ambiguous OCR ("重名按钮" x2) + visual hints -> transparent fallback to Vision!
    r2 = reg.locate(
        img,
        Locator(
            kind="ocr",
            ocr_text="重名按钮",
            a3=A3Spec(visual_appearance="左侧重名按钮", relative_anchor="屏幕左半边"),
        ),
    )
    assert r2.found is True
    assert r2.backend == "decision_expand_v2_guarded"
    assert r2.trace.get("ocr_fallback_reason") == "ocr_text_ambiguous:2"
    assert r2.api_calls >= 1


def test_adb_driver_uvc_stream_touch_coord_separation_and_bridge_guards(monkeypatch) -> None:
    # 1. 401/403 token errors must NEVER trigger auto-start bridge
    assert AdbDriver._is_bridge_unreachable_error(DeviceError("HTTP 401 Unauthorized")) is False
    assert AdbDriver._is_bridge_unreachable_error(DeviceError("HTTP 403 Forbidden")) is False
    assert AdbDriver._is_bridge_unreachable_error(DeviceError("Connection refused")) is True

    # 2. UVC hybrid stream_touch keeps capture-space coords separate from ADB physical coords
    drv = AdbDriver(serial="fake_pixel", uvc_device_index=0)
    monkeypatch.setattr("toco.devices.adb.driver.discover_adb_serial", lambda **kw: "fake_pixel")

    class _FakeGrabber:
        def grab_image(self, *, crop_content=True, wait_fresh=True):
            return Image.new("RGB", (486, 1080), (100, 100, 100))

        def stop(self):
            pass

    drv._uvc = _FakeGrabber()
    monkeypatch.setattr(drv, "_ensure_uvc", lambda: drv._uvc)
    shell_cmds: list[str] = []

    def fake_shell(*args, **kw):
        cmd_s = " ".join(str(a) for a in args)
        shell_cmds.append(cmd_s)
        if args[:2] == ("dumpsys", "display"):
            return "DisplayViewport{type=INTERNAL, displayId=0, uniqueId='local:1', logicalFrame=Rect(0, 0 - 1080, 2400)}"
        return "Pixel 8a"

    def fake_adb(*args, **kw):
        shell_cmds.append(" ".join(str(a) for a in args))
        return b""

    monkeypatch.setattr(drv, "_shell", fake_shell)
    monkeypatch.setattr(drv, "_adb", fake_adb)
    drv.connect()

    # Pass UVC capture-space center (243, 540) -> ADB physical MUST be (540, 1200)
    tid = drv.touch_down(243, 540, ttl_ms=15000)
    assert any("motionevent DOWN 540 1200" in c for c in shell_cmds), shell_cmds
    at = drv.active_touch()
    # active_touch returns capture-space coords so pixel_to_norm(..., (486, 1080)) stays [500, 500]!
    assert at is not None and at["x_px"] == 243 and at["y_px"] == 540

    # touch_move to (365, 810) -> ADB physical MUST be ~ (811, 1800) without double-scaling!
    drv.touch_move(tid, 365, 810, steps=1, step_delay_ms=10)
    assert any("motionevent MOVE 811 1800" in c for c in shell_cmds), shell_cmds
    drv.touch_up(tid)
    drv.close()


def test_sandbox_frame_escape_guard_ignore_see_auth_and_single_frame_distill(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "toco.db")
    media = MediaStore(tmp_path / "media")
    sid, root_id = store.create_session(title="sb_sec")
    recorder = RunRecorder_stub = None
    from toco.tools.recorder import RunRecorder

    recorder = RunRecorder(store, sid, root_id)
    im = _img((245, 245, 245), box=(40, 120, 240, 260))

    def dec_handler(payload, _call_no):
        qs = payload["questions"]
        ans: dict[str, Any] = {}
        for k in qs:
            if k == "popup_present":
                ans[k] = _noul(0.95)
            elif k == "popup_kind":
                ans[k] = _choice("auth_or_risk" if "登录" in str(qs.get("ans", "")) else "ad_or_noise", 0.96)
            elif k == "ans":
                ans[k] = _noul(0.92)
            elif k == "target_exist":
                ans[k] = _noul(0.96)
            elif k == "target_x":
                ans[k] = _choice("25", 0.95)
            elif k == "target_y":
                ans[k] = _choice("25", 0.95)
            elif k.startswith("f_"):
                ans[k] = _noul(0.90)
        return ans

    def fake_ocr(paths: list[str]):
        return (
            [{"path": p, "width": 360, "height": 720, "blocks": [{"text": "普通内容", "x0": 0.1, "y0": 0.2, "x1": 0.6, "y1": 0.25, "conf": 0.99}]} for p in paths],
            2.0,
        )

    drv = _FakeDriver([im, im, im])
    orch = ScriptOrchestrator(
        driver=drv,
        gate=DeviceGate(tmp_path / "dev.lock"),
        decision_client=_StubDecisionClient(dec_handler),
        media=media,
        recorder=recorder,
        ocr_runner=fake_ocr,
    )

    # 1. Generator frame escape (`gi_frame`) MUST be blocked at AST level
    r_esc = orch.run_script("g = (x for x in [1])\nf = g.gi_frame", profile="full", sleep_fn=lambda _: None)
    assert r_esc["status"] == "syntax_error" and "gi_frame" in str(r_esc)

    # 2. Pure-touch press_key("ENTER") MUST fail in sandbox
    r_ent = orch.run_script('press_key("ENTER")', profile="full", sleep_fn=lambda _: None)
    assert r_ent["status"] == "escalated"

    # 3. guard(popup_ad="ignore") actually ignores ad popups + see("当前是登录页") returns True without self-destructing + single-frame distill works!
    code = """
with guard(popup_ad="ignore"):
    tap(intent="页面按钮", wait="instant")
is_login = see("当前屏幕是否是登录页")
s = snapshot("one")
d = distill(s, "普通内容")
result = {"is_login": is_login, "kept": d["kept_paragraph_count"]}
"""
    r_ok = orch.run_script(code, profile="full", sleep_fn=lambda _: None)
    assert r_ok["status"] == "ok", r_ok
    assert r_ok["result"]["is_login"] is True
    assert r_ok["result"]["kept"] == 1
    assert len(drv.taps) == 1  # Did NOT tap popup close because popup_ad="ignore"!
    store.close()


def test_extract_items_low_conf_and_direct_coord_refine_reject() -> None:
    # 1. `conf` key (Apple Vision / RapidOCR schema) triggers `[low_conf]` tag when 0 < conf <= 0.35
    paras = _blocks_to_paragraphs(
        [
            {"text": "清晰标题", "x0": 0.1, "y0": 0.1, "x1": 0.5, "y1": 0.14, "conf": 0.98},
            {"text": "模糊大字99", "x0": 0.1, "y0": 0.2, "x1": 0.5, "y1": 0.24, "conf": 0.28},
        ]
    )
    assert "[low_conf]" not in paras[0]
    assert "[low_conf]" in paras[1]

    # 2. direct_coord zoom-crop refine rejects false-positive when r_exist < 0.50!
    im = _img(size=(1000, 2000))

    def responder(payload, call_no):
        if call_no == 1:
            return {
                "target_exist": _noul(0.95),
                "target_x": {"choice": "20", "confidence": 0.45, "probabilities": {"20": 0.55, "45": 0.45}},
                "target_y": _choice("25", 0.90),
                "popup_present": _noul(0.01),
                "popup_kind": _choice("none", 0.99),
            }
        # Zoomed crop reveals target does NOT actually exist!
        return {"r_exist": _noul(0.12), "r_x": _choice("25", 0.5), "r_y": _choice("25", 0.5)}

    res = locate_direct_coord(_StubDecisionClient(responder), im, "不存在的按钮", auto_refine=True)
    assert res["route"] == "NOT_ON_PAGE"
    assert res["point_norm"] is None


def test_roadbook_v2_fixes_and_gateway_401_spillover_and_crop_sidecar(tmp_path: Path) -> None:
    # 1. Transitive private helpers in inspect_macros_source
    src = """
ALIAS = "demo"
def _leaf():
    return 1
def _mid():
    return _leaf() + 1
def public_fn():
    \"\"\"doc\"\"\"
    return _mid()
"""
    info = inspect_macros_source(src, namespace_prefix="macros.demo")
    assert "_leaf" in info["functions"][0]["source"]
    assert "_mid" in info["functions"][0]["source"]

    # 2. Self-loop parent_chain fix + ASCII primary_macro_ns + long-macro Decision rerank + _device outline_only
    decision_calls = []

    def rerank_handler(payload, _n):
        decision_calls.append(payload)
        return {k: _noul(0.9) for k in payload["questions"]}

    mgr = RoadbookV2Manager(
        kb_dir=tmp_path / "kb",
        traces_dir=tmp_path / "traces",
        decision_client=_StubDecisionClient(rerank_handler),
    )
    long_macros = 'ALIAS = "demo"\n' + "\n".join(
        f'def fn_{i}():\n    """doc {i}"""\n    x = {i}\n    y = x + 1\n    z = y + 2\n    return z\n'
        for i in range(6)
    )
    mgr.save_app_roadbook(
        slug="demo_app",
        app_name="演示应用",
        aliases=["演示", "demo_app"],
        pages={
            "home": {"title": "首页", "parent": "", "summary": "首页", "aliases": ["主页"], "body": "# 首页"},
            "sub": {"title": "子页", "parent_chain": ["home", "sub"], "summary": "子页", "aliases": ["设置项"], "body": "# 子页"},
        },
        macros_code=long_macros,
    )
    q = mgr.query_roadbook("demo_app", goal="打开设置项", top_k_nodes=3)
    assert q["macro_namespace"] == "macros.demo"
    # Even though total_pages (2) <= top_k (3), long macros MUST trigger Decision rerank!
    assert len(decision_calls) == 1
    sub_pg = next(p for p in q["pages"] if p["id"] == "sub")
    assert sub_pg["parent_chain"] == ["home", "sub"]  # No self-loop!

    dev_outline = mgr.query_roadbook("_device", outline_only=True)
    assert dev_outline["macros_mode"] == "catalog" and dev_outline["macros_source"] == ""

    # 3. DecisionKeyPoolGateway spills over on 401/403 & forwards model in health_probe
    class _AuthFailPrimary:
        def create_decision(self, payload, max_attempts=1):
            return {"api_ok": False, "http_status": 401, "response": {"error": "invalid key"}}

        def health_probe(self, *, model="gemini-decision-2"):
            return {"ok": False, "model": model}

    class _OkFallback:
        def create_decision(self, payload):
            return {"api_ok": True, "http_status": 200, "response": {"answers": {}}}

        def health_probe(self, *, model="gemini-decision-2"):
            return {"ok": True, "model": model}

    pool = DecisionKeyPoolGateway(_AuthFailPrimary(), _OkFallback())
    out = pool.create_decision({"model": "gemini-decision-2"})
    assert out["api_ok"] is True and out["key_tier"] == "fallback_paid_spillover"
    hp = pool.health_probe(model="gemini-decision-2")
    assert hp["ok"] is True and hp["model"] == "gemini-decision-2"

    # 4. MediaStore cross-process crop sidecar persistence
    ms1 = MediaStore(tmp_path / "m_sidecar")
    mid, _, _ = ms1.save_image(_img(size=(500, 1000)), tag="src")
    cid, _, _ = ms1.save_image(_img(size=(200, 400)), tag="crop")
    ms1.register_crop(cid, source_media_id=mid, box_norm=[100.0, 200.0, 500.0, 600.0], source_size=(500, 1000))
    ms2 = MediaStore(tmp_path / "m_sidecar")  # Fresh instance simulates another process
    meta = ms2.get_crop_meta(cid)
    assert meta is not None and meta["full_box_norm"] == [100.0, 200.0, 500.0, 600.0]


def test_all_12_app_roadbooks_and_macros_hygiene() -> None:
    kb_dir = REPO_ROOT / "knowledge_base"
    apps_dir = kb_dir / "apps"
    app_dirs = sorted(p for p in apps_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
    assert len(app_dirs) >= 7

    forbidden = re.compile(
        r"\bGboard\b|Decision-[12]|\bxy\s*=\s*[\(\[]\s*\d|[xy]\s*[≈~=]\s*\d{2,4}|\(\d{2,4}\s*,\s*\d{2,4}\)|"
        r"method\s*=|clear_first\s*=|press_enter\s*=|press_key\(\s*[\"'](?:ENTER|DELETE)|deals_feed",
        re.IGNORECASE,
    )

    # Device macros pass AST safety check
    dev_m = kb_dir / "device_macros.py"
    assert dev_m.is_file()
    ok_dev, err_dev = _validate_macro_code_safety(dev_m.read_text(encoding="utf-8"))
    assert ok_dev, err_dev

    for app_dir in app_dirs:
        idx = app_dir / "index.md"
        assert idx.is_file(), f"Missing index.md in {app_dir.name}"
        idx_txt = idx.read_text(encoding="utf-8")
        idx_meta, idx_body = parse_frontmatter(idx_txt)
        for req_k in ("slug", "app_name", "alias", "packages"):
            assert idx_meta.get(req_k), f"{app_dir.name}/index.md missing {req_k}"
        assert "## 用户个人经验" in idx_body, f"{app_dir.name}/index.md missing user tips section"
        assert "## 页面导航地图" in idx_body, f"{app_dir.name}/index.md missing nav map section"
        assert not forbidden.search(idx_txt), f"{app_dir.name}/index.md matched forbidden pattern: {forbidden.findall(idx_txt)}"

        mpath = app_dir / "macros.py"
        if mpath.is_file():
            ok_m, err_m = _validate_macro_code_safety(mpath.read_text(encoding="utf-8"))
            assert ok_m, f"{app_dir.name}/macros.py AST error: {err_m}"

        for pfile in sorted((app_dir / "pages").glob("*.md")):
            ptxt = pfile.read_text(encoding="utf-8")
            pmeta, _ = parse_frontmatter(ptxt)
            for req_k in ("id", "title", "summary", "aliases"):
                assert pmeta.get(req_k), f"{app_dir.name}/pages/{pfile.name} missing {req_k}"
            assert pmeta.get("parent") != pfile.stem, f"Self-loop parent in {app_dir.name}/pages/{pfile.name}"
            assert not forbidden.search(ptxt), f"{app_dir.name}/pages/{pfile.name} matched forbidden: {forbidden.findall(ptxt)}"

    # Verify manager loads every app with ASCII macro_namespace
    mgr = RoadbookV2Manager(kb_dir=kb_dir, traces_dir=kb_dir.parent / "data" / "episode_traces")
    for app_info in mgr.list_apps()["apps"]:
        assert app_info["macro_namespace"].isascii(), f"Non-ASCII macro_namespace: {app_info}"


def test_sandbox_hardening_blocks_operator_frame_attrs_bare_except_and_l2_swipe_drag(tmp_path: Path) -> None:
    from toco.tools.python_sandbox import validate_sandbox_code
    from toco.tools.script_sandbox import SCRIPT_PROFILES, validate_script_ast

    # 1. `operator` blocked in both read-only python_sandbox and script_sandbox
    assert validate_sandbox_code("import operator\nx = operator.attrgetter('__class__')") is not None
    ok_op, err_op, _ = validate_script_ast("import operator\nx = operator.attrgetter('__class__')", SCRIPT_PROFILES["full"])
    assert not ok_op and "operator" in str(err_op)

    # 2. Bare `except:` rejected so scripts cannot swallow `_WorkerHostHalt(BaseException)`
    ok_bare, err_bare, _ = validate_script_ast("try:\n    tap(exact_text='A')\nexcept:\n    pass\n", SCRIPT_PROFILES["full"])
    assert not ok_bare and "except" in str(err_bare)

    # 3. Relative import & private symbol import rejected
    ok_rel, _, _ = validate_script_ast("from . import foo\n", SCRIPT_PROFILES["full"])
    assert not ok_rel
    ok_priv, _, _ = validate_script_ast("from math import _secret\n", SCRIPT_PROFILES["full"])
    assert not ok_priv

    # 4. Runtime `getattr(gen, "gi_frame")` blocked in script_sandbox
    drv = _FakeDriver([_img()])
    client = _StubDecisionClient(lambda p, n: {})
    rt_sec = TocoRuntime(
        TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "sec_data", knowledge_base_dir=tmp_path / "sec_kb"),
        driver=drv,
        decision_client=client,
    )
    try:
        orch = rt_sec.script_runner
        res_gi = orch.run_script(
            "g = (i for i in range(1))\nresult = getattr(g, 'gi_frame', None)\n",
            summary="probe gi_frame",
            profile="full",
            sleep_fn=lambda _: None,
        )
        assert res_gi["status"] == "runtime_error"

        # 5. L2 operator profile now allows direct normalized coords in swipe/drag,
        #    while explicit `allow_hardcoded_xy=False` custom profiles remain supported if ever needed.
        res_sw = orch.run_script(
            "p = (500, 800)\nq = (500, 200)\nswipe(start=p, end=q)\n",
            summary="l2 swipe coord allowed",
            profile="operator",
            sleep_fn=lambda _: None,
        )
        assert res_sw["status"] == "ok"

        res_dr = orch.run_script(
            "drag({'xy': [100, 200]}, {'xy': [400, 500]})\n",
            summary="l2 drag coord allowed",
            profile="operator",
            sleep_fn=lambda _: None,
        )
        assert res_dr["status"] == "ok"
    finally:
        rt_sec.close()


def test_self_audit_wave2_supervision_mcp_actions_ocr_direct_coord_and_fallback_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from toco.tools.extract_items import decision_pick_images
    from toco.tools.text_input import TextInputContext, TextInputRegistry

    # 1. takeover/resume when idle MUST fail with NO_ACTIVE_SUBTASK on MCP & ValueError on supervisor
    drv = _FakeDriver([_img(), _img()])
    settings = TocoSettings(data_dir=tmp_path / "rt_idle")
    rt = TocoRuntime(settings, driver=drv, decision_client=_StubDecisionClient(lambda p, n: {}))
    try:
        with pytest.raises(ValueError):
            rt.supervisor.takeover(reason="idle takeover")
        with pytest.raises(ValueError):
            rt.supervisor.resume(handover_note="idle resume")

        srv = build_mcp_server(rt)
        fn_sub = srv._tool_manager._tools["subtask_control"].fn
        tk_out = json.loads(fn_sub(action="takeover")[0].text)
        assert tk_out["ok"] is False and tk_out["error_code"] == "NO_ACTIVE_SUBTASK"
        rs_out = json.loads(fn_sub(action="resume")[0].text)
        assert rs_out["ok"] is False and rs_out["error_code"] == "NO_ACTIVE_SUBTASK"

        # 2. L2 touch_move(dx_norm=...) is allowed to pass validation into action layer;
        #    invalid touch_id fails cleanly and 3 consecutive errors still trip 3-error escalation!
        st_out = json.loads(fn_sub(action="start", goal="l2 err test", supervision="strict")[0].text)
        tok = st_out["data"]["supervisor_token"]
        fn_tm = srv._tool_manager._tools["touch_move"].fn
        e1 = json.loads(fn_tm(touch_id="t1", dx_norm=100.0)[0].text)
        assert e1["ok"] is False and e1["error_code"] != "L2_COORD_FORBIDDEN"
        e2 = json.loads(fn_tm(touch_id="t1", dy_norm=50.0)[0].text)
        assert e2["ok"] is False and e2["error_code"] != "L2_COORD_FORBIDDEN"
        e3 = json.loads(fn_tm(touch_id="t1", dx_norm=10.0)[0].text)
        assert e3["status"] == "escalate"
        fn_sub(action="finish", supervisor_token=tok)

        # 3. long_press populates before_screenshot_id
        lp_env = rt.actions.long_press(Locator(kind="coord", x=500.0, y=500.0), duration_ms=500, wait_after_s=0.0)
        assert lp_env.ok is True and lp_env.data.get("before_screenshot_id")
    finally:
        rt.close()

    # 4. TextInputRegistry accepts "pure_touch_clipboard_chip"
    reg = TextInputRegistry()
    assert "pure_touch_clipboard_chip" in reg.available_methods()
    assert "pure_touch_clipboard_chip" in reg._strategies

    # 5. OcrLocatorBackend >=2 stripped-prefix matches report ocr_text_ambiguous:2 (not not_found)
    ocr_be = OcrLocatorBackend(
        ocr_runner=lambda _paths: [
            {
                "blocks": [
                    {"text": "🔍搜索", "x0": 0.1, "y0": 0.2, "x1": 0.3, "y1": 0.25},
                    {"text": "★搜索", "x0": 0.1, "y0": 0.5, "x1": 0.3, "y1": 0.55},
                ]
            }
        ]
    )
    loc_res = ocr_be.locate(_img(), Locator(kind="ocr", ocr_text="搜索"))
    assert loc_res.found is False and loc_res.error == "ocr_text_ambiguous:2"

    # 6. direct_coord refine: missing r_exist -> NOT_ON_PAGE; failed refine on uncertain coarse -> API_ERROR
    im = _img()
    flat_probs = {f"{i:02d}": 1.0 / 50.0 for i in range(50)}

    class _SeqClient:
        def __init__(self, responses):
            self._responses = list(responses)
            self._idx = 0

        def create_decision(self, payload):
            r = self._responses[min(self._idx, len(self._responses) - 1)]
            self._idx += 1
            return r

    c_none = _SeqClient(
        [
            {
                "api_ok": True,
                "response": {
                    "answers": {
                        "target_exist": _noul(0.95),
                        "target_x": {"choice": "25", "probabilities": flat_probs},
                        "target_y": {"choice": "25", "probabilities": flat_probs},
                    }
                },
            },
            {
                "api_ok": True,
                "response": {
                    "answers": {
                        # r_exist omitted on purpose!
                        "r_x": _choice("25", 0.9),
                        "r_y": _choice("25", 0.9),
                    }
                },
            },
        ]
    )
    r_none = locate_direct_coord(c_none, im, "tiny button", check_popup=False, auto_refine=True)
    assert r_none["route"] == "NOT_ON_PAGE" and r_none["api_calls"] == 2

    c_err = _SeqClient(
        [
            {
                "api_ok": True,
                "response": {
                    "answers": {
                        "target_exist": _noul(0.95),
                        "target_x": {"choice": "25", "probabilities": flat_probs},
                        "target_y": {"choice": "25", "probabilities": flat_probs},
                    }
                },
            },
            {"api_ok": False, "http_status": 500, "response": {"error": "server error"}},
        ]
    )
    r_err = locate_direct_coord(c_err, im, "tiny button", check_popup=False, auto_refine=True)
    assert r_err["route"] == "API_ERROR" and r_err["api_ok"] is False and r_err["api_calls"] == 2

    # 7. decision_pick_images: all API errors MUST return api_ok=False and picked_indices=[]
    class _AlwaysFailClient:
        def create_decision(self, payload):
            return {"api_ok": False, "http_status": 503, "response": {"error": "down"}}

    dp = decision_pick_images(_AlwaysFailClient(), [_img(), _img()], "选最关键图")
    assert dp["api_ok"] is False and dp["picked_indices"] == [] and dp["api_calls"] == 2

    # 8. Fallback-only Gemini key configures runtime & doctor() cleanly
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY_FALLBACK", "fake-fallback-only-key-1234567890")
    s_fb = TocoSettings(repo_root=tmp_path / "empty_repo", data_dir=tmp_path / "fb_rt")
    rt_fb = TocoRuntime(s_fb, driver=_FakeDriver([_img()]))
    try:
        rep_fb = rt_fb.doctor(probe_gemini=False)
        assert rep_fb["gemini"]["configured"] is True
        assert rep_fb["gemini"]["fallback_configured"] is True
        assert getattr(rt_fb.decision_client, "_api_key", None) == "fake-fallback-only-key-1234567890"
        assert getattr(rt_fb.decision_client, "key_source", None) == "env:GEMINI_API_KEY_FALLBACK"
    finally:
        rt_fb.close()


def test_round4_direct_coord_bimodal_strip_recovery_and_error_detail(tmp_path: Path) -> None:
    from toco.tools.direct_coord import _extract_axis_modes

    im = _img(size=(486, 1080))
    keys = [f"{i:02d}" for i in range(50)]
    centers = {k: (i + 0.5) * 20.0 for i, k in enumerate(keys)}

    # 1. _extract_axis_modes detects two well-separated peaks
    bimodal_y = {"04": 0.45, "05": 0.05, "14": 0.40, "15": 0.10}
    modes = _extract_axis_modes(bimodal_y, keys, centers)
    assert len(modes) == 2 and abs(modes[0] - modes[1]) >= 120.0

    class _SeqClient:
        def __init__(self, responses):
            self._responses = list(responses)
            self._idx = 0

        def create_decision(self, payload):
            r = self._responses[min(self._idx, len(self._responses) - 1)]
            self._idx += 1
            return r

    # 2. Wide-bar context-loss recovery: narrow Pass 1 rejects -> Pass 2 full-width horizontal strip rescues (api_calls == 3)
    wide_x = {f"{i:02d}": 1.0 / 25.0 for i in range(10, 35)}
    sharp_y = {"04": 0.96, "05": 0.04}
    c_wide = _SeqClient(
        [
            {
                "api_ok": True,
                "response": {
                    "answers": {
                        "target_exist": _noul(0.97),
                        "target_x": {"choice": "22", "probabilities": wide_x},
                        "target_y": {"choice": "04", "probabilities": sharp_y},
                    }
                },
            },
            # Narrow 0.40 box loses dark-theme top bar context and rejects
            {"api_ok": True, "response": {"answers": {"r_exist": _noul(0.15), "r_x": _choice("25", 0.5), "r_y": _choice("25", 0.5)}}},
            # Full-width horizontal strip preserves context and succeeds
            {
                "api_ok": True,
                "response": {
                    "answers": {
                        "r_exist": _noul(0.95),
                        "r_x": _choice("20", 0.95),
                        "r_y": _choice("12", 0.95),
                    }
                },
            },
        ]
    )
    r_wide = locate_direct_coord(c_wide, im, "顶部搜索框", check_popup=False, auto_refine=True)
    assert r_wide["route"] == "TAP_DIRECT" and r_wide["refined"] is True and r_wide["api_calls"] == 3
    assert r_wide["refine_info"]["recovered_via"] == "strip_primary_y"
    assert r_wide["refine_info"]["roi_box_norm"][0] == 0.0 and r_wide["refine_info"]["roi_box_norm"][2] == 1000.0

    # 3. Bimodal X/Y cross-pairing recovery: Pass 1 box rejects -> Pass 2 primary-Y strip rejects -> Pass 3 alt-Y strip succeeds!
    bimodal_x = {"10": 0.52, "42": 0.48}
    bimodal_y2 = {"04": 0.52, "25": 0.48}  # y~90 (search box) vs y~510 (result card)
    c_bimodal = _SeqClient(
        [
            {
                "api_ok": True,
                "response": {
                    "answers": {
                        "target_exist": _noul(0.96),
                        "target_x": {"choice": "10", "probabilities": bimodal_x},
                        "target_y": {"choice": "04", "probabilities": bimodal_y2},
                    }
                },
            },
            # Pass 1 narrow box rejects
            {"api_ok": True, "response": {"answers": {"r_exist": _noul(0.08), "r_x": _choice("25", 0.5), "r_y": _choice("25", 0.5)}}},
            # Pass 2 primary-Y strip (top search box) rejects
            {"api_ok": True, "response": {"answers": {"r_exist": _noul(0.12), "r_x": _choice("25", 0.5), "r_y": _choice("25", 0.5)}}},
            # Pass 3 alt-Y strip (result card around y=510) succeeds!
            {"api_ok": True, "response": {"answers": {"r_exist": _noul(0.94), "r_x": _choice("20", 0.95), "r_y": _choice("25", 0.95)}}},
        ]
    )
    r_bi = locate_direct_coord(c_bimodal, im, "下方结果卡片", check_popup=False, auto_refine=True)
    assert r_bi["route"] == "TAP_DIRECT" and r_bi["refined"] is True and r_bi["api_calls"] == 4
    assert r_bi["refine_info"]["recovered_via"] == "strip_alt_y_1"
    assert 400.0 <= r_bi["point_norm"][1] <= 620.0

    # 4. Script sandbox NOT_ON_PAGE error exposes both coarse exist and refine r_exist when rejected_by_refine
    c_rej = _SeqClient(
        [
            {
                "api_ok": True,
                "response": {
                    "answers": {
                        "target_exist": _noul(0.96),
                        "target_x": {"choice": "25", "probabilities": {f"{i:02d}": 1.0 / 50.0 for i in range(50)}},
                        "target_y": {"choice": "25", "probabilities": {f"{i:02d}": 1.0 / 50.0 for i in range(50)}},
                    }
                },
            },
            {"api_ok": True, "response": {"answers": {"r_exist": _noul(0.11), "r_x": _choice("25", 0.5), "r_y": _choice("25", 0.5)}}},
            {"api_ok": True, "response": {"answers": {"r_exist": _noul(0.14), "r_x": _choice("25", 0.5), "r_y": _choice("25", 0.5)}}},
        ]
    )
    rt = TocoRuntime(
        TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "r4_rej", knowledge_base_dir=tmp_path / "kb_rej"),
        driver=_FakeDriver([im, im]),
        decision_client=c_rej,
    )
    try:
        res_rej = rt.script_runner.run_script('tap(intent="不存在的高歧义按钮")', profile="full", sleep_fn=lambda _: None)
        assert res_rej["status"] == "escalated" and res_rej["reason"] == "action_error"
        assert "粗定位 exist=0.96" in res_rej["detail"] and "局部精修复核 r_exist=0.14" in res_rej["detail"]

        # 5. LongshotProxy `.path` raises actionable AttributeError pointing to data.snapshots
        res_ls = rt.script_runner.run_script(
            'with longshot("demo") as shot:\n    pass\nresult = shot.path\n',
            profile="full",
            sleep_fn=lambda _: None,
        )
        assert res_ls["status"] == "runtime_error"
        assert "data.snapshots['longshot_demo']['path']" in res_ls["detail"]
    finally:
        rt.close()


def test_round4_text_input_anti_empty_paste_and_reverify_and_launcher_open_app(tmp_path: Path) -> None:
    from toco.tools.text_input import GboardChipStrategy, TextInputContext, detect_clipboard_paste_effect

    # 1. detect_clipboard_paste_effect: static frames -> False; toolbar-only change -> True; toolbar+upper change -> False
    base = Image.new("RGB", (360, 720), (245, 245, 245))
    toolbar_only = base.copy()
    ImageDraw.Draw(toolbar_only).rectangle((100, 430, 260, 465), fill=(30, 30, 30))
    toolbar_and_upper = toolbar_only.copy()
    ImageDraw.Draw(toolbar_and_upper).rectangle((60, 140, 220, 175), fill=(20, 20, 20))

    assert detect_clipboard_paste_effect(base, base, [500.0, 620.0])["suspected_empty_paste"] is False
    empty_chk = detect_clipboard_paste_effect(base, toolbar_only, [500.0, 620.0])
    assert empty_chk["suspected_empty_paste"] is True
    ok_chk = detect_clipboard_paste_effect(base, toolbar_and_upper, [500.0, 620.0])
    assert ok_chk["suspected_empty_paste"] is False

    # 2. GboardChipStrategy returns clipboard_paste_no_effect when toolbar reacts but upper EditText never updates
    class _PasteDriver(_FakeDriver):
        def is_ime_visible(self):
            return True

    drv_empty = _PasteDriver([base, toolbar_only, toolbar_only])
    strat = GboardChipStrategy(refresh_wait_s=0.0, retry_wait_s=0.0, verify_paste_effect=True)
    strat.set_cached_anchor("portrait", [500.0, 620.0])
    client_yes = _StubDecisionClient(lambda p, n: {"answer": _noul(0.95)})
    ctx_empty = TextInputContext(
        driver=drv_empty,
        locators=LocatorRegistry(Decision1LocatorBackend(client_yes)),
        decision_client=client_yes,
    )
    out_empty = strat.input_text(ctx_empty, "测试纯触控粘贴")
    assert out_empty.ok is False and out_empty.error_code == "clipboard_paste_no_effect"

    # 3. Slow refresh Tier-1 reverify keeps cached anchor alive instead of evicting
    drv_slow = _PasteDriver([base, base, toolbar_and_upper])
    strat_slow = GboardChipStrategy(refresh_wait_s=0.0, retry_wait_s=0.01, verify_paste_effect=True)
    strat_slow.set_cached_anchor("portrait", [500.0, 620.0])
    calls = {"n": 0}

    def _slow_chip(p, n):
        calls["n"] += 1
        return {"answer": _noul(0.05 if calls["n"] == 1 else 0.95)}

    c_slow = _StubDecisionClient(_slow_chip)
    ctx_slow = TextInputContext(
        driver=drv_slow,
        locators=LocatorRegistry(Decision1LocatorBackend(c_slow)),
        decision_client=c_slow,
    )
    out_slow = strat_slow.input_text(ctx_slow, "慢刷新测试")
    assert out_slow.ok is True and out_slow.data["strategy_tier"] == "cached_anchor_reverify"
    assert strat_slow.get_cached_anchor("portrait") == [500.0, 620.0]

    # 4. open_app skips redundant HOME press when foreground_app is already system launcher
    class _LauncherDriver(_FakeDriver):
        def foreground_app(self):
            return {"package": "com.google.android.apps.nexuslauncher", "activity": ".NexusLauncherActivity"}

    drv_lnch = _LauncherDriver([base, base, base])
    c_lnch = _StubDecisionClient(
        lambda p, n: {
            "ans": _noul(0.95),
            "target_exist": _noul(0.96),
            "target_x": _choice("25", 0.95),
            "target_y": _choice("25", 0.95),
            "popup_present": _noul(0.01),
            "popup_kind": _choice("none", 0.99),
        }
    )
    rt_lnch = TocoRuntime(
        TocoSettings(repo_root=tmp_path, data_dir=tmp_path / "lnch", knowledge_base_dir=REPO_ROOT / "knowledge_base"),
        driver=drv_lnch,
        decision_client=c_lnch,
    )
    try:
        r_open = rt_lnch.script_runner.run_script('macros.open_app("设置", package="com.android.settings")', profile="full", sleep_fn=lambda _: None)
        assert r_open["status"] == "ok"
        assert "home" not in [k.lower() for k in drv_lnch.keys]
    finally:
        rt_lnch.close()
