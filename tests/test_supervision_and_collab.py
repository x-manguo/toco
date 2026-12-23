"""Offline unit tests for shared supervision core, MCP subtask_control soft_lock, and MobileWorld collab agent."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw
import pytest

from toco.config import TocoSettings
from toco.core.supervision import (
    SubtaskSupervisor,
    compute_masked_dhash,
    compute_masked_screen_change,
    dhash_hamming,
    draw_action_marker,
)
from toco.core.types import DeviceIdentity
from toco.hosts.mcp_server import build_mcp_server
from toco.runtime.controller import TocoRuntime
from toco.storage.db import RunStore
from toco.storage.media import MediaStore


def _make_screen(bg: tuple[int, int, int], *, top_bar_color: tuple[int, int, int] = (20, 20, 20), box: tuple[int, int, int, int] | None = None, box_color: tuple[int, int, int] = (20, 120, 220)) -> Image.Image:
    im = Image.new("RGB", (360, 800), bg)
    draw = ImageDraw.Draw(im)
    # Top 4% status bar (0..32px)
    draw.rectangle((0, 0, 360, 28), fill=top_bar_color)
    if box is not None:
        draw.rectangle(box, fill=box_color)
    return im


def test_masked_change_and_dhash_ignore_status_bar_clock_ticks():
    img1 = _make_screen((245, 245, 245), top_bar_color=(10, 10, 10), box=(40, 200, 300, 340))
    # Change ONLY top status bar pixels (simulating clock 10:01 -> 10:02 and notification icon)
    img2 = _make_screen((245, 245, 245), top_bar_color=(250, 250, 250), box=(40, 200, 300, 340))
    delta = compute_masked_screen_change(img1, img2)
    assert delta["screen_changed"] is False
    assert delta["changed_ratio"] == 0.0
    assert dhash_hamming(compute_masked_dhash(img1), compute_masked_dhash(img2)) == 0

    # Real content change in body MUST be detected
    img3 = _make_screen((245, 245, 245), top_bar_color=(10, 10, 10), box=(40, 480, 300, 680), box_color=(220, 40, 40))
    delta2 = compute_masked_screen_change(img1, img3)
    assert delta2["screen_changed"] is True
    assert dhash_hamming(compute_masked_dhash(img1), compute_masked_dhash(img3)) > 4


def test_subtask_supervisor_cross_process_sqlite_watchdog_and_collage(tmp_path: Path):
    db_path = tmp_path / "toco.db"
    media = MediaStore(tmp_path / "media")
    # Simulate two independent MCP stdio server processes sharing the same SQLite WAL DB!
    store_l3 = RunStore(db_path)
    store_l2 = RunStore(db_path)
    sup_l3 = SubtaskSupervisor(media=media, store=store_l3)
    sup_l2 = SubtaskSupervisor(media=media, store=store_l2)

    img_a = _make_screen((245, 245, 245), box=(40, 180, 300, 300), box_color=(30, 100, 200))
    img_b = _make_screen((235, 240, 250), box=(40, 450, 320, 660), box_color=(200, 60, 60))
    mid_a, _, _ = media.save_image(img_a, tag="a")
    mid_b, _, _ = media.save_image(img_b, tag="b")

    # 1. L3 starts subtask in process A -> L2 in process B immediately sees active worker state
    sup_l3.start(goal="Edit contact phone", checkpoint_every=3, unchanged_limit=2)
    assert sup_l2.is_active() is True
    assert sup_l2.check_write_allowed() is None

    # 2. L2 runs step 1 (screen changes A -> B)
    r1 = sup_l2.record_step(
        tool="tap",
        args_brief="500,300",
        intent="点击编辑按钮",
        before_img=img_a,
        after_img=img_b,
        before_media_id=mid_a,
        after_media_id=mid_b,
        point_norm=[500.0, 300.0],
    )
    assert r1["triggered"] is False and r1["steps_until_checkpoint"] == 2

    # 3. L2 taps twice with NO screen change -> R1 UNCHANGED_STREAK(2) fires & locks!
    r2 = sup_l2.record_step(
        tool="tap",
        args_brief="800,100",
        intent="点保存按钮",
        before_img=img_b,
        after_img=img_b,
        before_media_id=mid_b,
        after_media_id=mid_b,
        point_norm=[800.0, 100.0],
    )
    assert r2["triggered"] is False
    r3 = sup_l2.record_step(
        tool="tap",
        args_brief="800,100",
        intent="再次点保存按钮",
        before_img=img_b,
        after_img=img_b,
        before_media_id=mid_b,
        after_media_id=mid_b,
        point_norm=[800.0, 100.0],
    )
    assert r3["triggered"] is True
    assert r3["kind"] == "escalate"
    pkt = r3["packet"]
    assert "UNCHANGED_STREAK(2)" in pkt["trigger"]
    assert pkt["collage_media_id"] is not None
    assert "点保存按钮" in pkt["ledger"]
    assert media.get_path(pkt["collage_media_id"]).is_file()

    # 4. Both L2 and L3 processes see the hard soft_lock immediately via SQLite WAL
    assert sup_l2.check_write_allowed() is not None
    assert sup_l3.load_state().status == "escalated_locked"

    # 5. L3 takes over in process A -> unlocks for L3 and logs [L3] step -> resumes L2
    sup_l3.takeover(reason="Fix red end time")
    assert sup_l3.check_write_allowed() is None
    r4 = sup_l3.record_step(
        tool="tap",
        args_brief="500,600",
        intent="改为 PM",
        before_img=img_b,
        after_img=img_a,
        before_media_id=mid_b,
        after_media_id=mid_a,
        point_norm=[500.0, 600.0],
    )
    assert r4["triggered"] is False
    sup_l3.resume(checkpoint_every=5, handover_note="已改 PM，请点保存")
    assert sup_l2.check_write_allowed() is None
    assert "[L3]" in sup_l2.get_status()["ledger"]

    # 6. Page oscillation A -> B -> A -> B detection
    for step_i, (bi, ai, bm, am) in enumerate(
        [(img_a, img_b, mid_a, mid_b), (img_b, img_a, mid_b, mid_a), (img_a, img_b, mid_a, mid_b), (img_b, img_a, mid_b, mid_a)],
        start=1,
    ):
        rr = sup_l2.record_step(
            tool="swipe",
            args_brief="up",
            intent=f"osc {step_i}",
            before_img=bi,
            after_img=ai,
            before_media_id=bm,
            after_media_id=am,
            start_norm=[500.0, 750.0],
            end_norm=[500.0, 250.0],
        )
        if rr.get("triggered"):
            assert "PAGE_OSCILLATION" in rr["packet"]["trigger"] or "PAGE_LOOP" in rr["packet"]["trigger"]
            break
    else:
        raise AssertionError("Expected page loop/oscillation watchdog trigger")

    # 7. Action marker renders cleanly on both tap and swipe
    mk_tap = draw_action_marker(img_a, "tap", point_norm=[500.0, 500.0])
    mk_swipe = draw_action_marker(img_a, "swipe", start_norm=[500.0, 800.0], end_norm=[500.0, 200.0])
    assert mk_tap.size == img_a.size and mk_swipe.size == img_a.size

    sup_l3.finish(summary="done")
    assert sup_l2.is_active() is False

    # 8. Filling multiple form fields on the same screen (tap + type_text) MUST NOT falsely trigger PAGE_LOOP!
    sup_l3.start(goal="Fill email form", checkpoint_every=20, unchanged_limit=2)
    f0 = _make_screen((250, 250, 250), box=(30, 120, 330, 170), box_color=(220, 220, 220))
    f1 = _make_screen((250, 250, 250), box=(30, 120, 330, 170), box_color=(180, 200, 230))
    f2 = _make_screen((250, 250, 250), box=(30, 200, 330, 250), box_color=(180, 200, 230))
    f3 = _make_screen((250, 250, 250), box=(30, 280, 330, 330), box_color=(180, 200, 230))
    for idx, (tool, bi, ai) in enumerate(
        [("tap", f0, f1), ("type_text", f1, f2), ("tap", f2, f1), ("type_text", f1, f3), ("tap", f3, f2), ("type_text", f2, f3)],
        start=1,
    ):
        res = sup_l2.record_step(
            tool=tool,
            args_brief=f"field_{idx}",
            intent=f"fill {idx}",
            before_img=bi,
            after_img=ai,
            point_norm=[180.0, 200.0],
        )
        assert res["triggered"] is False, f"Unexpected false loop on form step {idx}: {res}"
    sup_l3.finish(summary="form done")
    store_l3.close()
    store_l2.close()


def test_mcp_subtask_control_hard_locks_runaway_worker(tmp_path: Path):
    class FakeDriver:
        def __init__(self) -> None:
            self.taps = 0
            self.screen = _make_screen((245, 245, 245), box=(40, 200, 300, 340))

        def identity(self) -> DeviceIdentity:
            return DeviceIdentity(driver="fake", serial="fake0", model="FakePhone", screen_width=360, screen_height=800)

        def screenshot(self) -> Image.Image:
            return self.screen.copy()

        def foreground_app(self) -> dict[str, Any]:
            return {"package": "com.example.app", "activity": ".Main", "display_id": "0"}

        def tap(self, x: int, y: int) -> None:
            self.taps += 1

        def double_tap(self, x: int, y: int, interval_ms: int = 80) -> None:
            self.taps += 1

        def long_press(self, x: int, y: int, duration_ms: int = 800) -> None:
            self.taps += 1

        def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 350) -> None:
            pass

        def press_key(self, key: str) -> None:
            pass

    class _MockVisionClient:
        def create_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
            qs = payload.get("questions", {})
            if "same_state" in qs:
                return {
                    "api_ok": True,
                    "http_status": 200,
                    "latency_ms": 5.0,
                    "response": {"answers": {"same_state": {"noul": 0.96, "confidence": 0.99}}, "usage": {"total_input_tokens": 100}},
                }
            return {
                "api_ok": True,
                "http_status": 200,
                "latency_ms": 5.0,
                "response": {
                    "answers": {
                        "visible": {"noul": 0.96, "confidence": 0.99},
                        "col": {"choice": "c3", "probabilities": {"c3": 0.96, "none": 0.01}},
                        "row": {"choice": "r6", "probabilities": {"r6": 0.96, "none": 0.01}},
                    },
                    "usage": {"total_input_tokens": 100},
                },
            }

        def health_probe(self, *, model: str = "gemini-decision-2") -> dict[str, Any]:
            return {"ok": True}

    driver = FakeDriver()
    settings = TocoSettings(
        data_dir=tmp_path / "data",
        knowledge_base_dir=tmp_path / "kb",
    )
    rt = TocoRuntime(settings, driver=driver, decision_client=_MockVisionClient())
    server = build_mcp_server(rt)
    tools = {t.name: t.fn for t in server._tool_manager.list_tools()}
    assert "subtask_control" in tools

    # In IDLE mode, L3 tap(x, y) works transparently without supervision lock
    res0 = json.loads(tools["tap"](x=500, y=500)[0].text)
    assert res0["ok"] is True and "supervision" not in res0["data"]
    assert driver.taps == 1

    # Start subtask with unchanged_limit=2
    st_start = json.loads(tools["subtask_control"](action="start", goal="Test lock", checkpoint_every=10, unchanged_limit=2)[0].text)
    assert st_start["ok"] is True

    # L2 direct normalized coords on single-step tap are now ALLOWED (still fully watched by unchanged-screen watchdog!)
    r1 = json.loads(tools["tap"](x=500, y=500)[0].text)
    assert r1["ok"] is True and r1["status"] == "ok" and driver.taps == 2

    # 2nd identical unchanged tap triggers escalate soft_lock
    r2 = json.loads(tools["tap"](visual_appearance="确认按钮")[0].text)
    assert r2["status"] == "escalate" and driver.taps == 3
    assert r2["data"]["supervision"]["packet"]["collage_media_id"] is not None

    # 3rd tap MUST be blocked by soft_lock with ZERO physical touch!
    r3 = json.loads(tools["tap"](visual_appearance="确认按钮")[0].text)
    assert r3["ok"] is False and r3["status"] == "blocked" and r3["error_code"] == "SUBTASK_LOCKED"
    assert driver.taps == 3  # Physical tap count did NOT increase!

    # L3 inspects step 1 with HD image, then takes over (receives HD latest screenshot!) and finishes
    insp = tools["subtask_control"](action="inspect_step", step_no=1, include_image=True, marked=True)
    insp_data = json.loads(insp[0].text)
    assert insp_data["ok"] is True and insp_data["data"]["step_record"]["tool"] == "tap"
    assert len(insp) == 2  # JSON + ImageContent

    # Unauthorized takeover without supervisor_token MUST be blocked (blocks runaway L2 self-unlock!)
    tk_denied = json.loads(tools["subtask_control"](action="takeover")[0].text)
    assert tk_denied["ok"] is False and tk_denied["error_code"] == "SUPERVISOR_TOKEN_REQUIRED"

    sup_tok = st_start["data"]["supervisor_token"]
    tk = tools["subtask_control"](action="takeover", supervisor_token=sup_tok)
    assert len(tk) == 2  # takeover delivers lossless latest HD screenshot for precise aiming!
    r4 = json.loads(tools["tap"](x=200, y=200)[0].text)
    assert r4["ok"] is True and driver.taps == 4

    tools["subtask_control"](action="finish", summary="done", supervisor_token=sup_tok)
    assert rt.supervisor.is_active() is False
    rt.store.close()


def test_collab_mw_agent_pre_finish_review_and_checkpoint_handoff():
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_collab_agent import TocoCollabMobileWorldAgent

    img1 = _make_screen((245, 245, 245), box=(40, 200, 300, 340), box_color=(30, 120, 220))
    img2 = _make_screen((240, 245, 235), box=(40, 420, 300, 560), box_color=(40, 180, 90))
    img3 = _make_screen((250, 240, 235), box=(80, 280, 320, 420), box_color=(210, 110, 40))

    def _assert_valid_gemini_history(contents: list[dict[str, Any]]) -> None:
        assert contents, "contents must be non-empty"
        for i, msg in enumerate(contents):
            assert msg["role"] in ("user", "model")
            assert msg.get("parts"), f"empty parts at idx {i}"
            if i > 0:
                assert msg["role"] != contents[i - 1]["role"], f"consecutive {msg['role']} turns at {i}"

    class ScriptedWorkerLLM:
        def __init__(self) -> None:
            self.calls = 0
            self.seen_guidance: list[str] = []

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            _assert_valid_gemini_history(contents)
            self.calls += 1
            last_str = json.dumps(contents[-1], ensure_ascii=False)
            if "supervisor_guidance" in last_str:
                self.seen_guidance.append(last_str)
            if self.calls == 1:
                fc = {"id": "w1", "name": "open_app", "args": {"app_name": "Chrome"}}
            elif self.calls == 2:
                fc = {"id": "w2", "name": "tap", "args": {"x": 500, "y": 250}}
            else:
                # Worker prematurely submits wrong Fahrenheit answer "29"
                fc = {"id": "w3", "name": "finish_task", "args": {"status": "completed", "summary": "Read 29", "answer": "29"}}
            return {
                "ok": True,
                "data": {
                    "usageMetadata": {"promptTokenCount": 400, "candidatesTokenCount": 20, "thoughtsTokenCount": 15},
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"thought": True, "text": f"Worker step {self.calls} reasoning."},
                                    {"functionCall": fc},
                                ],
                            },
                        }
                    ],
                },
            }

    class ScriptedSupervisorLLM:
        def __init__(self) -> None:
            self.calls = 0

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            _assert_valid_gemini_history(contents)
            self.calls += 1
            if self.calls == 1:
                # Woken at CHECKPOINT(2/2): everything looks fine, let worker continue!
                fc = {"id": "s1", "name": "delegate_worker", "args": {"instruction": "Looks good, continue.", "checkpoint_every": 10}}
            elif self.calls == 2:
                # Woken at PRE_FINISH_REVIEW: inspect step 2 first (0 env steps!)
                fc = {"id": "s2", "name": "inspect_worker_step", "args": {"step_no": 2, "include_image": True, "marked": True}}
            else:
                # Caught °F -> °C mistake and corrects answer directly at 0 env steps!
                fc = {"id": "s3", "name": "approve_finish", "args": {"summary": "Converted 29F to -2C", "answer": "-2"}}
            return {
                "ok": True,
                "data": {
                    "usageMetadata": {"promptTokenCount": 1200, "candidatesTokenCount": 30, "thoughtsTokenCount": 25},
                    "candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [{"functionCall": fc}]}}],
                },
            }

    w_llm = ScriptedWorkerLLM()
    s_llm = ScriptedSupervisorLLM()
    agent = TocoCollabMobileWorldAgent(
        worker_llm_client=w_llm,
        supervisor_llm_client=s_llm,
        checkpoint_every=2,
        pre_finish_verify=True,
    )
    agent.initialize("What is Beijing's highest temperature today in Celsius?")

    # Step 1: worker opens Chrome (0 supervisor calls)
    _, a1 = agent.predict({"screenshot": img1})
    assert a1.model_dump(exclude_none=True) == {"action_type": "open_app", "app_name": "Chrome"}
    assert s_llm.calls == 0

    # Step 2: worker taps (still 0 supervisor calls)
    _, a2 = agent.predict({"screenshot": img2})
    assert a2.model_dump(exclude_none=True)["action_type"] == "click"
    assert s_llm.calls == 0

    # Step 3: checkpoint(2/2) fires -> Supervisor wakes up (call 1) -> delegates back at 0 env steps ->
    # Worker immediately runs & calls finish_task(answer="29") -> intercepted by PRE_FINISH_REVIEW ->
    # Supervisor wakes up (call 2 inspect_worker_step + call 3 approve_finish(answer="-2")) ALL IN STEP 3!
    pred3, a3 = agent.predict({"screenshot": img3})
    assert a3.model_dump(exclude_none=True) == {"action_type": "answer", "text": "-2"}
    assert s_llm.calls == 3
    assert len(w_llm.seen_guidance) == 1
    assert agent.stats["checkpoints"] == 1
    assert agent.stats["reviews"] == 1
    assert agent.stats["approvals"] == 1
    assert agent.stats["inspect_steps"] == 1
    assert "[COLLAB STATS]" in pred3
    usage = agent.get_total_token_usage()
    assert usage["prompt_tokens"] == 3 * 400 + 3 * 1200
    agent.done()


def test_collab_mw_agent_takeover_and_reset_worker_context():
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_collab_agent import TocoCollabMobileWorldAgent

    img1 = _make_screen((245, 245, 245), box=(40, 200, 300, 340), box_color=(30, 120, 220))
    img2 = _make_screen((240, 245, 235), box=(40, 420, 300, 560), box_color=(40, 180, 90))

    def _check_alt(contents: list[dict[str, Any]]) -> None:
        for i, msg in enumerate(contents):
            assert msg["role"] in ("user", "model") and msg.get("parts")
            if i > 0:
                assert msg["role"] != contents[i - 1]["role"]

    class StuckWorkerLLM:
        def __init__(self) -> None:
            self.calls = 0
            self.lens: list[int] = []

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            _check_alt(contents)
            self.calls += 1
            self.lens.append(len(contents))
            if self.calls <= 2:
                fc = {"id": f"w{self.calls}", "name": "tap", "args": {"x": 800, "y": 100}}
            else:
                fc = {"id": f"w{self.calls}", "name": "finish_task", "args": {"status": "completed", "summary": "Saved!"}}
            return {
                "ok": True,
                "data": {
                    "usageMetadata": {"promptTokenCount": 300, "candidatesTokenCount": 15},
                    "candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [{"functionCall": fc}]}}],
                },
            }

    class TakeoverSupervisorLLM:
        def __init__(self) -> None:
            self.calls = 0
            self.wake_image_counts: list[int] = []
            self.saw_hd_guard: bool = False

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            _check_alt(contents)
            self.calls += 1
            if self.calls == 1:
                # Confirm wake-up packet attached ONLY 1 image (the collage), NOT latest HD screenshot!
                first_imgs = [p for p in contents[0]["parts"] if "inlineData" in p]
                self.wake_image_counts.append(len(first_imgs))
                # Deliberately attempt coordinate tap directly from collage -> 0-step HD guard must intercept!
                fc = {"id": "s1", "name": "tap", "args": {"x": 500, "y": 600}}
            elif self.calls == 2:
                # Guard must have delivered single HD latest screenshot in functionResponse!
                fr = contents[-1]["parts"][0]["functionResponse"]
                assert fr["response"]["ok"] is False and "collage" in fr["response"]["error"].lower()
                assert fr.get("parts") and "inlineData" in fr["parts"][0]
                self.saw_hd_guard = True
                # Now re-issue tap on the verified HD screenshot!
                fc = {"id": "s2", "name": "tap", "args": {"x": 500, "y": 600}}
            elif self.calls == 3:
                # Hand back to worker with fresh reset context
                fc = {
                    "id": "s3",
                    "name": "delegate_worker",
                    "args": {"instruction": "Fixed PM toggle; verify and finish.", "reset_worker_context": True},
                }
            else:
                fc = {"id": "s4", "name": "approve_finish", "args": {"summary": "Verified complete"}}
            return {
                "ok": True,
                "data": {
                    "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 20},
                    "candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [{"functionCall": fc}]}}],
                },
            }

    w_llm = StuckWorkerLLM()
    s_llm = TakeoverSupervisorLLM()
    agent = TocoCollabMobileWorldAgent(
        worker_llm_client=w_llm,
        supervisor_llm_client=s_llm,
        unchanged_limit=2,
        checkpoint_every=9,
        pre_finish_verify=True,
    )
    agent.initialize("Save calendar event")

    # Step 1 & 2: worker taps same spot on identical img1 -> step 3 triggers UNCHANGED_STREAK(2)
    agent.predict({"screenshot": img1})
    agent.predict({"screenshot": img1})
    # Step 3: img1 still unchanged -> Watchdog escalates with 1 collage image -> HD guard fires at 0 env steps ->
    # Supervisor re-issues verified tap (500, 600)!
    pred3, act3 = agent.predict({"screenshot": img1})
    assert "[L3 TAKEOVER Action]" in pred3
    assert act3.model_dump(exclude_none=True)["action_type"] == "click"
    assert s_llm.wake_image_counts == [1]
    assert s_llm.saw_hd_guard is True
    assert agent.stats["escalations"] == 1
    assert agent.stats["supervisor_env_steps"] == 1

    # Step 4: screen changes to img2 -> Supervisor delegates back with reset_worker_context=True ->
    # Worker sees fresh length-1 contents, calls finish_task -> intercepted -> Supervisor approves!
    _, act4 = agent.predict({"screenshot": img2})
    assert act4.model_dump(exclude_none=True) == {"action_type": "finished"}
    assert w_llm.lens[-1] == 1  # Confirmed worker context was cleanly reset!
    assert agent.stats["approvals"] == 1
    agent.done()


def test_compact_9panel_collage_incremental_window_and_scroll_watchdogs(tmp_path: Path):
    from toco.core.supervision import choose_collage_layout, detect_scroll_anomaly

    # 1. Exact compact layout table for 1..9 (0 blanks except 1 blank at n=7; 4->2x2, 5->5x1, 9->3x3)
    assert choose_collage_layout(1) == (1, 1)
    assert choose_collage_layout(2) == (2, 1)
    assert choose_collage_layout(3) == (3, 1)
    assert choose_collage_layout(4) == (2, 2)
    assert choose_collage_layout(5) == (5, 1)
    assert choose_collage_layout(6) == (3, 2)
    assert choose_collage_layout(7) == (4, 2)
    assert choose_collage_layout(8) == (4, 2)
    assert choose_collage_layout(9) == (3, 3)

    # 2. Incremental collage window (starts after last_reviewed_step), zero text labels, exact COLLAGE MAP
    media = MediaStore(tmp_path / "media")
    sup = SubtaskSupervisor(media=media, store=None)
    st_init = sup.start(goal="Check incremental collage", checkpoint_every=9, unchanged_limit=2)
    tok1 = st_init["supervisor_token"]

    screens = [
        _make_screen((245, 245, 245), box=(20 + i * 22, 120 + i * 45, 120 + i * 22, 240 + i * 45), box_color=(30 + i * 15, 100, 210 - i * 15))
        for i in range(12)
    ]
    mids = [media.save_image(im, tag=f"sc{i}")[0] for i, im in enumerate(screens)]

    # Window 1: 3 steps (tap, tap, swipe) -> then report() -> 3 marked + 1 CURRENT = 4 tiles -> 2x2!
    for i in range(3):
        r = sup.record_step(
            tool="tap" if i < 2 else "swipe",
            args_brief=f"a{i}",
            intent=f"plain note {i+1}",
            before_img=screens[i],
            after_img=screens[i + 1],
            before_media_id=mids[i],
            after_media_id=mids[i + 1],
            point_norm=[300.0 + i * 50, 400.0] if i < 2 else None,
            start_norm=[500.0, 750.0] if i == 2 else None,
            end_norm=[500.0, 250.0] if i == 2 else None,
        )
        assert r["triggered"] is False
    pkt1 = sup.report(summary="mid report", latest_media_id=mids[3])
    assert pkt1["collage_layout"] == "2x2"
    assert len(pkt1["collage_tiles"]) == 4
    assert pkt1["collage_steps"] == [1, 2, 3]
    assert pkt1["collage_tiles"][-1]["kind"] == "current"
    assert pkt1["collage_tiles"][-1]["media_id"] == mids[3]
    assert "COLLAGE MAP" in pkt1["collage_map"] and mids[3] in pkt1["collage_map"]

    # L3 resumes -> last_reviewed_step advances to 3!
    res_info = sup.resume(checkpoint_every=9, handover_note="continue")
    assert res_info["last_reviewed_step"] == 3

    # Window 2: 4 new steps (steps 4..7) -> report() -> 4 marked + 1 CURRENT = 5 tiles -> 5x1 horizontal!
    for idx, i in enumerate(range(3, 7)):
        sup.record_step(
            tool="tap",
            args_brief=f"b{idx}",
            before_img=screens[i],
            after_img=screens[i + 1],
            before_media_id=mids[i],
            after_media_id=mids[i + 1],
            point_norm=[250.0, 300.0 + idx * 60],
        )
    pkt2 = sup.report(summary="second report", latest_media_id=mids[7])
    assert pkt2["collage_layout"] == "5x1"
    assert pkt2["collage_steps"] == [4, 5, 6, 7]  # Strictly incremental (steps 1..3 NOT re-included!)
    assert len(pkt2["collage_tiles"]) == 5

    # 3. 0-token BLIND_SCROLL_STREAK (6 consecutive swipes) triggers escalation
    sup.finish()
    sup.start(goal="Blind scroll test", checkpoint_every=9, unchanged_limit=2)
    triggered_scroll = None
    for i in range(6):
        rr = sup.record_step(
            tool="swipe",
            args_brief="up",
            before_img=screens[i],
            after_img=screens[i + 1],
            before_media_id=mids[i],
            after_media_id=mids[i + 1],
            start_norm=[500.0, 770.0],
            end_norm=[500.0, 270.0],
        )
        if rr.get("triggered"):
            triggered_scroll = rr["packet"]["trigger"]
            break
    assert triggered_scroll is not None and "BLIND_SCROLL_STREAK" in triggered_scroll

    # 4. 0-token SCROLL_OSCILLATION (up -> down -> up -> down) triggers escalation
    sup.finish()
    sup.start(goal="Scroll oscillation test", checkpoint_every=9, unchanged_limit=2)
    dirs = [("up", 770.0, 270.0), ("down", 270.0, 770.0), ("up", 770.0, 270.0), ("down", 270.0, 770.0)]
    triggered_osc = None
    for i, (d, sy, ey) in enumerate(dirs):
        rr = sup.record_step(
            tool="swipe",
            args_brief=d,
            before_img=screens[i],
            after_img=screens[i + 1],
            before_media_id=mids[i],
            after_media_id=mids[i + 1],
            start_norm=[500.0, sy],
            end_norm=[500.0, ey],
        )
        if rr.get("triggered"):
            triggered_osc = rr["packet"]["trigger"]
            break
    assert triggered_osc is not None and "SCROLL_OSCILLATION" in triggered_osc
    assert detect_scroll_anomaly([]) is None

