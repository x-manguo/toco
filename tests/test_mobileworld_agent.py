"""Offline unit tests for TocoMobileWorldAgent (zero Docker / zero live API calls)."""
from __future__ import annotations

from typing import Any

import pytest
from PIL import Image, ImageDraw


def test_toco_mw_agent_readonly_crop_zoom_python_and_actions():
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_mw_agent import TocoMobileWorldAgent

    # Build a synthetic 1080x2400 phone screenshot with a colored patch at top-left quadrant
    img = Image.new("RGB", (1080, 2400), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle((100, 200, 300, 400), fill=(20, 120, 220))

    class ScriptedMWLLM:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self._idx = 0
            self._script: list[dict[str, Any]] = [
                # Step 1, internal turn 1: crop_zoom top-left [0, 0, 500, 500] (0 env steps!)
                {
                    "ok": True,
                    "data": {
                        "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 20, "thoughtsTokenCount": 30},
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {"thought": True, "text": "Zoom top-left quadrant first."},
                                        {
                                            "functionCall": {
                                                "id": "c1",
                                                "name": "crop_zoom",
                                                "args": {"x0": 0, "y0": 0, "x1": 500, "y1": 500},
                                            },
                                            "thoughtSignature": "SIG1",
                                        },
                                    ],
                                }
                            }
                        ],
                    },
                },
                # Step 1, internal turn 2: run_python arithmetic (0 env steps!)
                {
                    "ok": True,
                    "data": {
                        "usageMetadata": {"promptTokenCount": 600, "candidatesTokenCount": 25, "thoughtsTokenCount": 20},
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "id": "c2",
                                                "name": "run_python",
                                                "args": {"code": "result = 12 * 3 + 6"},
                                            }
                                        }
                                    ],
                                }
                            }
                        ],
                    },
                },
                # Step 1, internal turn 3: tap center (500, 500) inside crop_zoom -> full (250, 250) -> px ~(270, 600)
                {
                    "ok": True,
                    "data": {
                        "usageMetadata": {"promptTokenCount": 700, "candidatesTokenCount": 20, "thoughtsTokenCount": 15},
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "id": "c3",
                                                "name": "tap",
                                                "args": {"x": 500, "y": 500, "coord_frame": "__CROP_ID__"},
                                            }
                                        }
                                    ],
                                }
                            }
                        ],
                    },
                },
                # Step 2: swipe with direction="left" + explicit coords -> explicit coords win -> drag
                {
                    "ok": True,
                    "data": {
                        "usageMetadata": {"promptTokenCount": 800, "candidatesTokenCount": 20, "thoughtsTokenCount": 10},
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "id": "c4",
                                                "name": "swipe",
                                                "args": {
                                                    "direction": "left",
                                                    "start_x": 900,
                                                    "start_y": 300,
                                                    "end_x": 100,
                                                    "end_y": 300,
                                                },
                                            }
                                        }
                                    ],
                                }
                            }
                        ],
                    },
                },
                # Step 3: open_app("Messages") -> normalized to "SMS"
                {
                    "ok": True,
                    "data": {
                        "usageMetadata": {"promptTokenCount": 850, "candidatesTokenCount": 15, "thoughtsTokenCount": 10},
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {"functionCall": {"id": "c5", "name": "open_app", "args": {"app_name": "Messages"}}}
                                    ],
                                }
                            }
                        ],
                    },
                },
                # Step 4: finish_task with answer -> JSONAction(action_type="answer", text="42")
                {
                    "ok": True,
                    "data": {
                        "usageMetadata": {"promptTokenCount": 900, "candidatesTokenCount": 15, "thoughtsTokenCount": 10},
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "id": "c6",
                                                "name": "finish_task",
                                                "args": {"status": "completed", "answer": "42", "summary": "Computed 42"},
                                            }
                                        }
                                    ],
                                }
                            }
                        ],
                    },
                },
            ]

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            self.calls.append({"contents": contents, "tools": tools})
            resp = self._script[self._idx]
            self._idx += 1
            # Inject the actual crop_id produced in step 1 into script entry #3
            if self._idx == 3:
                crop_id = contents[2]["parts"][0]["functionResponse"]["response"]["coord_frame_id"]
                resp["data"]["candidates"][0]["content"]["parts"][0]["functionCall"]["args"]["coord_frame"] = crop_id
            return resp

    llm = ScriptedMWLLM()
    agent = TocoMobileWorldAgent(
        model_name="gemini-4-hydrogen",
        llm_client=llm,  # type: ignore[arg-type]
        enable_user_interaction=True,
    )
    agent.initialize("Compute 12*3+6 and return the number.")

    # Step 1: internally executes crop_zoom + run_python, then emits click at mapped full coords
    pred1, act1 = agent.predict({"screenshot": img})
    d1 = act1.model_dump(exclude_none=True)
    assert d1["action_type"] == "click"
    assert abs(d1["x"] - 270) <= 2 and abs(d1["y"] - 600) <= 2
    assert "Zoom top-left" in pred1
    assert "ReadOnly:" in pred1 and "crop_zoom(ok=True" in pred1 and "run_python(ok=True,res=42)" in pred1

    # Verify run_python returned 42 to the LLM on turn 3
    py_fr = llm.calls[2]["contents"][4]["parts"][0]["functionResponse"]["response"]
    assert py_fr["ok"] is True and py_fr["result"] == 42

    # Step 2: swipe explicit coords -> drag
    _, act2 = agent.predict({"screenshot": img})
    d2 = act2.model_dump(exclude_none=True)
    assert d2["action_type"] == "drag"
    assert abs(d2["start_x"] - 971) <= 2 and abs(d2["end_x"] - 108) <= 2
    assert abs(d2["start_y"] - 720) <= 2 and abs(d2["end_y"] - 720) <= 2

    # Step 3: open_app("Messages") -> "SMS"
    _, act3 = agent.predict({"screenshot": img})
    assert act3.model_dump(exclude_none=True) == {"action_type": "open_app", "app_name": "SMS"}

    # Step 4: finish_task(answer="42") -> answer
    _, act4 = agent.predict({"screenshot": img})
    assert act4.model_dump(exclude_none=True) == {"action_type": "answer", "text": "42"}

    usage = agent.get_total_token_usage()
    assert usage["prompt_tokens"] == 500 + 600 + 700 + 800 + 850 + 900
    assert usage["completion_tokens"] > 0

    agent.done()
    assert agent._tmp_dir is None


def test_vertex_token_manager_retries_transient_refresh_error(monkeypatch):
    pytest.importorskip("requests")
    from benchmarks import vertex_client

    monkeypatch.setattr(vertex_client.time, "sleep", lambda _: None)

    class FlakyCreds:
        def __init__(self) -> None:
            self.valid = False
            self.token: str | None = None
            self.calls = 0

        def refresh(self, req: Any) -> None:
            self.calls += 1
            if self.calls < 3:
                raise OSError("transient SSL EOF")
            self.valid = True
            self.token = "tok_recovered"

    req_instances: list[object] = []

    def fake_req_cls() -> object:
        obj = object()
        req_instances.append(obj)
        return obj

    mgr = vertex_client.VertexTokenManager.__new__(vertex_client.VertexTokenManager)
    mgr._lock = vertex_client.threading.Lock()
    mgr._req_cls = fake_req_cls
    mgr._req = fake_req_cls()
    mgr._creds = FlakyCreds()

    tok = mgr.get_token(max_attempts=4)
    assert tok == "tok_recovered"
    assert mgr._creds.calls == 3
    assert len(req_instances) == 3  # Rebuilt after each transient failure


def test_toco_mw_agent_swipe_respects_explicit_distance_safely():
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_mw_agent import TocoMobileWorldAgent

    img = Image.new("RGB", (1080, 2400), (255, 255, 255))

    class DummyLLM:
        def generate(self, **kwargs: Any) -> dict[str, Any]:
            raise AssertionError("not called")

    agent = TocoMobileWorldAgent(llm_client=DummyLLM())  # type: ignore[arg-type]
    agent._latest_image = img

    act70, info70 = agent._to_json_action("swipe", {"direction": "up", "distance": 0.7})
    assert act70.model_dump(exclude_none=True)["action_type"] == "drag"
    assert info70["start_norm"] == [500.0, 820.0]
    assert info70["end_norm"] == [500.0, 220.0]

    _, info85 = agent._to_json_action("swipe", {"direction": "up", "distance": 0.85})
    assert info85["start_norm"] == [500.0, 820.0]
    assert info85["end_norm"] == [500.0, 220.0]

    act_td, _ = agent._to_json_action("open_app", {"app_name": "Taodian"})
    assert act_td.model_dump(exclude_none=True) == {"action_type": "open_app", "app_name": "淘店"}


def test_toco_mw_agent_handles_max_tokens_without_premature_finish():
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_mw_agent import TocoMobileWorldAgent
    from benchmarks.vertex_client import VertexGemini4Client

    # Default output budget must comfortably fit thinking + long email/abstract tool arguments
    dummy_client = VertexGemini4Client(project="p", token_manager=object())  # type: ignore[arg-type]
    assert dummy_client.max_output_tokens >= 16384

    img = Image.new("RGB", (1080, 2400), (255, 255, 255))

    class TruncatingLLM:
        def __init__(self) -> None:
            self.calls = 0
            self.last_prompt_texts: list[str] = []

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            self.calls += 1
            if contents and contents[-1].get("role") == "user":
                self.last_prompt_texts.append(
                    " ".join(p.get("text", "") for p in contents[-1].get("parts", []))
                )
            return {
                "ok": True,
                "data": {
                    "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 0, "thoughtsTokenCount": 4096},
                    "candidates": [
                        {
                            "finishReason": "MAX_TOKENS",
                            "content": {"role": "model", "parts": [{"thought": True, "text": "Long draft..."}]},
                        }
                    ],
                },
            }

    llm = TruncatingLLM()
    agent = TocoMobileWorldAgent(llm_client=llm)  # type: ignore[arg-type]
    agent.initialize("Reply with long abstract")
    _, act = agent.predict({"screenshot": img})
    assert llm.calls == 3
    assert any("MAX_TOKENS" in t for t in llm.last_prompt_texts)
    assert act.model_dump(exclude_none=True)["action_type"] == "wait"
    agent.done()


def test_toco_mw_agent_recovers_from_empty_parts_and_recitation():
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_mw_agent import TocoMobileWorldAgent

    img = Image.new("RGB", (1080, 2400), (255, 255, 255))

    class RecitationThenRecoverLLM:
        def __init__(self) -> None:
            self.calls = 0

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            # Vertex AI rejects any content item with missing/empty `parts` with HTTP 400!
            for msg in contents:
                parts = msg.get("parts")
                assert isinstance(parts, list) and len(parts) > 0, f"Invalid empty parts in history: {msg}"
            self.calls += 1
            if self.calls == 1:
                return {
                    "ok": True,
                    "data": {
                        "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 0},
                        "candidates": [{"finishReason": "RECITATION", "content": {"role": "model", "parts": []}}],
                    },
                }
            # Second call receives RECITATION paraphrase nudge preserving technical terms & metrics!
            nudge = " ".join(p.get("text", "") for p in contents[-1].get("parts", []))
            assert "RECITATION" in nudge
            assert "numerical metrics" in nudge and "technical terms" in nudge
            return {
                "ok": True,
                "data": {
                    "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 25},
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "id": "c_ok",
                                            "name": "type_text",
                                            "args": {"text": "DDPM introduces diffusion models for image synthesis."},
                                        }
                                    }
                                ],
                            },
                        }
                    ],
                },
            }

    llm = RecitationThenRecoverLLM()
    agent = TocoMobileWorldAgent(llm_client=llm)  # type: ignore[arg-type]
    agent.initialize("Reply with DDPM abstract")
    _, act = agent.predict({"screenshot": img})
    assert llm.calls == 2
    assert act.model_dump(exclude_none=True) == {
        "action_type": "input_text",
        "text": "DDPM introduces diffusion models for image synthesis.",
    }
    agent.done()


def test_toco_mw_agent_ask_user_default_enabled_and_clear_text():
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_mw_agent import TocoMobileWorldAgent

    img = Image.new("RGB", (1080, 2400), (255, 255, 255))

    class AskAndTypeLLM:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            self.calls.append({"contents": contents, "tools": tools, "sys": system_instruction})
            if len(self.calls) == 1:
                return {
                    "ok": True,
                    "data": {
                        "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 15},
                        "candidates": [
                            {
                                "finishReason": "STOP",
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "id": "ask1",
                                                "name": "ask_user",
                                                "args": {"question": "Which folder stores your invoices?"},
                                            }
                                        }
                                    ],
                                },
                            }
                        ],
                    },
                }
            return {
                "ok": True,
                "data": {
                    "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 15},
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "id": "t1",
                                            "name": "type_text",
                                            "args": {"text": "line1\nline2"},
                                        }
                                    }
                                ],
                            },
                        }
                    ],
                },
            }

    # Default GUI-Only config hides ask_user completely from tools & system prompt
    llm_default = AskAndTypeLLM()
    agent_default = TocoMobileWorldAgent(llm_client=llm_default)  # type: ignore[arg-type]
    agent_default.initialize("Tap something")
    agent_default._vertex_tools = agent_default._vertex_tools or []
    decls_default = {d["name"] for d in agent_default._vertex_tools[0]["functionDeclarations"]}
    assert "ask_user" not in decls_default
    assert "ask_user" not in agent_default._system_instruction
    agent_default.done()

    # Explicitly enabling enable_user_interaction=True exposes ask_user cleanly
    llm = AskAndTypeLLM()
    agent = TocoMobileWorldAgent(llm_client=llm, enable_user_interaction=True)  # type: ignore[arg-type]
    agent.initialize("Copy November invoice PDF to my invoice folder.")

    _, act1 = agent.predict({"screenshot": img})
    decls = {d["name"]: d for d in llm.calls[0]["tools"][0]["functionDeclarations"]}
    assert "ask_user" in decls
    assert "ask_user" in llm.calls[0]["sys"]
    assert "clear_text" not in decls["type_text"]["parameters"]["properties"]
    assert "newline" in decls["type_text"]["description"].lower()
    assert "0 env steps" not in decls["crop_zoom"]["description"]
    assert "dense data tables" in decls["crop_zoom"]["description"].lower()
    assert act1.model_dump(exclude_none=True) == {
        "action_type": "ask_user",
        "text": "Which folder stores your invoices?",
    }

    _, act2 = agent.predict(
        {"screenshot": img, "ask_user_response": "Documents/expense/invoice"}
    )
    fr_resp = llm.calls[1]["contents"][-1]["parts"][0]["functionResponse"]["response"]
    assert fr_resp["user_response"] == "Documents/expense/invoice"
    assert act2.model_dump(exclude_none=True) == {
        "action_type": "input_text",
        "text": "line1\nline2",
    }
    agent.done()


def test_user_agent_proxy_strips_unsupported_fields():
    from benchmarks.mobileworld.user_agent_proxy import sanitize_chat_payload

    cleaned = sanitize_chat_payload(
        {
            "model": "gemini-3.5-flash-lite",
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": 0.0,
            "frequency_penalty": 0.0,
            "presence_penalty": 0.0,
            "seed": 42,
        }
    )
    assert "frequency_penalty" not in cleaned
    assert "presence_penalty" not in cleaned
    assert "seed" not in cleaned
    assert cleaned["model"] == "gemini-3.5-flash-lite"
    assert cleaned["temperature"] == 0.0


def test_aistudio_gemma4_client_omits_thinking_level_and_retries_truncated_sse(monkeypatch, tmp_path):
    pytest.importorskip("requests")
    import json
    from benchmarks import vertex_client
    from benchmarks.mobileworld import toco_mw_agent

    monkeypatch.setattr(vertex_client.time, "sleep", lambda _: None)

    client = vertex_client.AIStudioGeminiClient(
        api_key="test-free-key",
        model="models/gemma-4-31b-it",
        thinking_level="MEDIUM",
        default_max_attempts=4,
    )
    assert client.url == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemma-4-31b-it:streamGenerateContent?alt=sse"
    )
    gen_cfg = client._build_generation_config()
    assert gen_cfg["thinkingConfig"] == {"includeThoughts": True}
    assert "thinkingLevel" not in gen_cfg["thinkingConfig"]

    seen_headers: list[dict[str, str]] = []
    call_count = 0

    class FakeResp:
        def __init__(self, status_code: int, lines: list[bytes]) -> None:
            self.status_code = status_code
            self._lines = lines
            self.text = "overloaded"

        def iter_lines(self, decode_unicode: bool = False):
            for ln in self._lines:
                yield ln

        def close(self) -> None:
            pass

    class FakeSession:
        def post(self, url, headers=None, data=None, stream=None, timeout=None):
            nonlocal call_count
            call_count += 1
            seen_headers.append(dict(headers or {}))
            if call_count == 1:
                return FakeResp(503, [])
            if call_count == 2:
                # Truncated SSE stream without finishReason or functionCall -> must retry!
                chunk = {"candidates": [{"content": {"role": "model", "parts": [{"thought": True, "text": "Half thought"}]}}]}
                return FakeResp(200, [f"data: {json.dumps(chunk)}".encode()])
            chunk = {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "role": "model",
                            "parts": [{"functionCall": {"name": "open_app", "args": {"app_name": "Mattermost"}}}],
                        },
                    }
                ],
                "usageMetadata": {"promptTokenCount": 200, "candidatesTokenCount": 10},
            }
            return FakeResp(200, [f"data: {json.dumps(chunk)}".encode()])

        def close(self) -> None:
            pass

    monkeypatch.setattr(client, "_session", lambda: FakeSession())
    res = client.generate(contents=[{"role": "user", "parts": [{"text": "hi"}]}], tools=[], system_instruction="sys")
    assert res["ok"] is True
    assert res["attempts"] == 3
    assert seen_headers[0]["x-goog-api-key"] == "test-free-key"
    parts = res["data"]["candidates"][0]["content"]["parts"]
    assert parts[0]["functionCall"]["name"] == "open_app"

    # Verify _get_shared_clients routes gemma-4-31b-it to AIStudioGeminiClient using GEMINI_DECISION_FREE_KEY
    keys_file = tmp_path / "keys.env"
    keys_file.write_text("GEMINI_DECISION_FREE_KEY=fake-free-key\n", encoding="utf-8")
    toco_mw_agent._SHARED_CLIENTS.clear()
    llm_obj, _ = toco_mw_agent._get_shared_clients(
        model_name="gemma-4-31b-it",
        llm_base_url="aistudio",
        api_key="empty",
        keys_file=str(keys_file),
    )
    assert isinstance(llm_obj, vertex_client.AIStudioGeminiClient)
    assert llm_obj.api_key == "fake-free-key"
    assert llm_obj.model == "gemma-4-31b-it"
    toco_mw_agent._SHARED_CLIENTS.clear()


def test_toco_mw_agent_rolls_back_history_on_llm_error_without_duplicating_task_goal():
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_mw_agent import TocoMobileWorldAgent

    img = Image.new("RGB", (1080, 2400), (255, 255, 255))

    class FlakyStep2LLM:
        def __init__(self) -> None:
            self.calls: list[list[dict[str, Any]]] = []

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            self.calls.append(contents)
            n = len(self.calls)
            if n == 1:
                return {
                    "ok": True,
                    "data": {
                        "candidates": [
                            {
                                "finishReason": "STOP",
                                "content": {
                                    "role": "model",
                                    "parts": [{"functionCall": {"id": "c1", "name": "open_app", "args": {"app_name": "Mail"}}}],
                                },
                            }
                        ]
                    },
                }
            if n == 2:
                return {"ok": False, "error": "HTTP 503: high demand"}
            return {
                "ok": True,
                "data": {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [{"functionCall": {"id": "c2", "name": "finish_task", "args": {"status": "completed", "summary": "done"}}}],
                            },
                        }
                    ]
                },
            }

    llm = FlakyStep2LLM()
    agent = TocoMobileWorldAgent(llm_client=llm)  # type: ignore[arg-type]
    agent.initialize("Check inbox")

    _, act1 = agent.predict({"screenshot": img})
    assert act1.model_dump(exclude_none=True) == {"action_type": "open_app", "app_name": "Mail"}

    pred2, act2 = agent.predict({"screenshot": img})
    assert "[LLM ERROR]" in pred2
    assert act2.model_dump(exclude_none=True) == {"action_type": "wait"}

    # Step 3 must cleanly match c1's functionResponse without re-injecting TASK GOAL / consecutive user turns
    _, act3 = agent.predict({"screenshot": img})
    assert act3.model_dump(exclude_none=True) == {"action_type": "finished"}
    roles = [m["role"] for m in llm.calls[2]]
    assert roles == ["user", "model", "user"]
    assert "functionResponse" in llm.calls[2][-1]["parts"][0]
    assert llm.calls[2][-1]["parts"][0]["functionResponse"]["id"] == "c1"
    agent.done()


def test_prune_old_images_keeps_env_slots_separate_from_readonly_crops():
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_mw_agent import TocoMobileWorldAgent

    class DummyLLM:
        def generate(self, **kwargs: Any) -> dict[str, Any]:
            raise AssertionError("not called")

    agent = TocoMobileWorldAgent(llm_client=DummyLLM(), keep_recent_images=2)  # type: ignore[arg-type]
    contents = [
        {"role": "user", "parts": [{"text": "goal"}, {"inlineData": {"mimeType": "image/png", "data": "E1"}, "_media_id": "e1"}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "tap", "response": {"screenshot_id": "e2"}, "parts": [{"inlineData": {"mimeType": "image/png", "data": "E2"}}]}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "crop_zoom", "response": {"screenshot_id": "c1"}, "parts": [{"inlineData": {"mimeType": "image/png", "data": "C1"}}]}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "crop_zoom", "response": {"screenshot_id": "c2"}, "parts": [{"inlineData": {"mimeType": "image/png", "data": "C2"}}]}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "crop_zoom", "response": {"screenshot_id": "c3"}, "parts": [{"inlineData": {"mimeType": "image/png", "data": "C3"}}]}}]},
    ]
    pruned = agent._prune_old_images(contents)
    # Both env screenshots E1 and E2 must still be preserved despite 3 crop_zoom images!
    assert "inlineData" in pruned[0]["parts"][1]
    assert "inlineData" in pruned[1]["parts"][0]["functionResponse"]["parts"][0]
    # Oldest crop_zoom (C1) is pruned, while latest 2 (C2, C3) stay!
    assert "parts" not in pruned[2]["parts"][0]["functionResponse"]
    assert "inlineData" in pruned[3]["parts"][0]["functionResponse"]["parts"][0]
    assert "inlineData" in pruned[4]["parts"][0]["functionResponse"]["parts"][0]


def test_model_profile_isolation_and_fullscreen_coord_frame_fallback():
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_mw_agent import (
        MW_SYSTEM_INSTRUCTION,
        TocoMobileWorldAgent,
        build_mw_system_instruction,
        resolve_model_profile,
    )

    assert resolve_model_profile("gemini-4-hydrogen") == ("default", "")
    assert resolve_model_profile("gemma-4-31b-it") == ("default", "")
    prof_name, prof_text = resolve_model_profile("gemini-3.5-flash-lite")
    assert prof_name == "flash-lite" and "placeholder" in prof_text.lower()
    assert "always call `crop_zoom`" in prof_text
    assert "Prefer in-app Search" not in prof_text
    assert resolve_model_profile("gemini-3.5-flash-lite", explicit_profile="none") == ("default", "")

    seen_sys: list[str] = []

    class CaptureLLM:
        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            seen_sys.append(system_instruction)
            # Tap using the full-screen step screenshot_id as coord_frame (regression test)
            first_text = contents[0]["parts"][0]["text"]
            mid = first_text.split("screenshot_id=")[1].split(")")[0]
            return {
                "ok": True,
                "data": {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "id": "c1",
                                            "name": "tap",
                                            "args": {"x": 500, "y": 500, "coord_frame": mid},
                                        }
                                    }
                                ],
                            },
                        }
                    ]
                },
            }

    img = Image.new("RGB", (1080, 2400), (255, 255, 255))

    # Flagship model with locator enabled gets exact unmodified MW_SYSTEM_INSTRUCTION
    g4_loc = TocoMobileWorldAgent(
        model_name="gemini-4-hydrogen",
        llm_client=CaptureLLM(),  # type: ignore[arg-type]
        decision_client=object(),  # type: ignore[arg-type]
    )
    g4_loc.initialize("Test")
    _, act_g4_loc = g4_loc.predict({"screenshot": img})
    assert seen_sys[-1] == MW_SYSTEM_INSTRUCTION
    assert act_g4_loc.model_dump(exclude_none=True)["action_type"] == "click"
    g4_loc.done()

    # Flagship pure-Hydrogen model (decision_client=None) hides Decision-1/locate cleanly
    g4 = TocoMobileWorldAgent(model_name="gemini-4-hydrogen", llm_client=CaptureLLM())  # type: ignore[arg-type]
    g4.initialize("Test")
    _, act_g4 = g4.predict({"screenshot": img})
    assert seen_sys[-1] == build_mw_system_instruction(enable_decision_locator=False)
    assert "Decision-1" not in seen_sys[-1]
    assert "locate(" not in seen_sys[-1]
    assert act_g4.model_dump(exclude_none=True)["action_type"] == "click"
    g4.done()

    # Flash-lite model automatically gets its dedicated guardrail overlay + full-frame coord fallback works
    fl = TocoMobileWorldAgent(
        model_name="gemini-3.5-flash-lite",
        llm_client=CaptureLLM(),  # type: ignore[arg-type]
        decision_client=object(),  # type: ignore[arg-type]
    )
    fl.initialize("Test")
    pred_fl, act_fl = fl.predict({"screenshot": img})
    assert seen_sys[-1].startswith(MW_SYSTEM_INSTRUCTION.rstrip())
    assert "Model-Specific Guardrails (flash-lite)" in seen_sys[-1]
    assert "coord_full_frame" in pred_fl
    assert abs(act_fl.model_dump(exclude_none=True)["x"] - 540) <= 2
    fl.done()


def test_mw_agent_optional_read_roadbook(tmp_path):
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_mw_agent import TocoMobileWorldAgent

    rb_dir = tmp_path / "roadbooks"
    rb_dir.mkdir()
    (rb_dir / "mastodon.md").write_text("# Mastodon Roadbook\n- Star is Favorite, Bookmark is in overflow menu.\n", encoding="utf-8")
    (rb_dir / "messages.md").write_text("# Messages Roadbook\n- SMS threads\n", encoding="utf-8")

    img = Image.new("RGB", (1080, 2400), (255, 255, 255))

    class RoadbookLLM:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.idx = 0

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            self.calls.append({"contents": contents, "tools": tools, "sys": system_instruction})
            self.idx += 1
            if self.idx == 1:
                return {
                    "ok": True,
                    "data": {
                        "candidates": [
                            {
                                "finishReason": "STOP",
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {"functionCall": {"id": "r1", "name": "read_roadbook", "args": {"name": "SMS"}}}
                                    ],
                                },
                            }
                        ]
                    },
                }
            return {
                "ok": True,
                "data": {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"functionCall": {"id": "r2", "name": "open_app", "args": {"app_name": "SMS"}}}
                                ],
                            },
                        }
                    ]
                },
            }

    # Disabled by default: read_roadbook tool must NOT be declared
    agent_off = TocoMobileWorldAgent(model_name="gemini-4-hydrogen", llm_client=RoadbookLLM())  # type: ignore[arg-type]
    agent_off.initialize("Open SMS")
    off_names = {d["name"] for d in agent_off._vertex_tools[0]["functionDeclarations"]}
    assert "read_roadbook" not in off_names
    agent_off.done()

    # Enabled via roadbook_dir: executes at 0 env steps with alias resolution ("SMS" -> "messages")
    llm = RoadbookLLM()
    agent_on = TocoMobileWorldAgent(
        model_name="gemini-3.5-flash-lite",
        roadbook_dir=rb_dir,
        llm_client=llm,  # type: ignore[arg-type]
    )
    agent_on.initialize("Open SMS")
    on_names = {d["name"] for d in agent_on._vertex_tools[0]["functionDeclarations"]}
    assert "read_roadbook" in on_names
    pred, act = agent_on.predict({"screenshot": img})
    assert act.model_dump(exclude_none=True) == {"action_type": "open_app", "app_name": "SMS"}
    assert "ReadOnly: read_roadbook(ok=True,name=messages)" in pred
    assert "App Roadbooks (Read-Only, 0 Steps — MANDATORY)" in llm.calls[0]["sys"]
    assert "MUST call `read_roadbook(name=...)`" in llm.calls[0]["sys"]
    rb_resp = llm.calls[1]["contents"][2]["parts"][0]["functionResponse"]["response"]
    assert rb_resp["ok"] is True and rb_resp["name"] == "messages" and "SMS threads" in rb_resp["content"]
    agent_on.done()

    # Flagship model with roadbook_dir gets optional (non-mandatory) roadbook guidance only
    agent_big_rb = TocoMobileWorldAgent(
        model_name="gemini-4-hydrogen",
        roadbook_dir=rb_dir,
        llm_client=RoadbookLLM(),  # type: ignore[arg-type]
    )
    assert "MANDATORY" not in agent_big_rb._system_instruction
    assert "App Roadbooks (Read-Only, 0 Steps)" in agent_big_rb._system_instruction
    agent_big_rb.done()


def test_visual_feedback_isolated_to_flash_lite_profile():
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_mw_agent import TocoMobileWorldAgent

    img_a = Image.new("RGB", (360, 800), (240, 240, 240))
    img_b = Image.new("RGB", (360, 800), (20, 90, 200))

    class TapLoopLLM:
        def __init__(self) -> None:
            self.seen_fr: list[dict[str, Any]] = []
            self.step = 0

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            self.step += 1
            last_parts = contents[-1].get("parts", [])
            if last_parts and "functionResponse" in last_parts[0]:
                self.seen_fr.append(last_parts[0]["functionResponse"]["response"])
            return {
                "ok": True,
                "data": {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "id": f"c{self.step}",
                                            "name": "tap",
                                            "args": {"x": 500, "y": 500},
                                        }
                                    }
                                ],
                            },
                        }
                    ]
                },
            }

    # Flagship model (default profile) stays ultra-thin: ZERO visual_feedback fields injected
    llm_big = TapLoopLLM()
    big = TocoMobileWorldAgent(model_name="gemini-4-hydrogen", llm_client=llm_big)  # type: ignore[arg-type]
    assert big._enable_visual_feedback is False
    big.initialize("Tap test")
    big.predict({"screenshot": img_a})
    big.predict({"screenshot": img_a})
    assert len(llm_big.seen_fr) == 1
    assert "screen_changed" not in llm_big.seen_fr[0]
    assert "unchanged_streak" not in llm_big.seen_fr[0]
    big.done()

    # Small model (flash-lite profile) gets pure-vision screen_changed & consecutive unchanged warning
    llm_small = TapLoopLLM()
    small = TocoMobileWorldAgent(model_name="gemini-3.5-flash-lite", llm_client=llm_small)  # type: ignore[arg-type]
    assert small._enable_visual_feedback is True
    small.initialize("Tap test")
    small.predict({"screenshot": img_a})
    small.predict({"screenshot": img_a})  # unchanged #1
    small.predict({"screenshot": img_a})  # unchanged #2 -> loop warning
    small.predict({"screenshot": img_b})  # changed -> streak resets
    assert len(llm_small.seen_fr) == 3
    assert llm_small.seen_fr[0]["screen_changed"] is False
    assert llm_small.seen_fr[0]["unchanged_streak"] == 1
    assert llm_small.seen_fr[1]["screen_changed"] is False
    assert llm_small.seen_fr[1]["unchanged_streak"] == 2
    assert "consecutive steps" in llm_small.seen_fr[1]["summary"]
    assert llm_small.seen_fr[2]["screen_changed"] is True
    assert "unchanged_streak" not in llm_small.seen_fr[2]
    small.done()


def test_vertex_client_401_force_refresh_and_sse_completeness_and_inline_error(monkeypatch):
    import json

    pytest.importorskip("requests")
    from benchmarks import vertex_client as vc

    monkeypatch.setattr(vc.time, "sleep", lambda _s: None)

    class FakeTokenMgr:
        def __init__(self) -> None:
            self.force_calls = 0
            self.normal_calls = 0

        def get_token(self, *, max_attempts: int = 4, force_refresh: bool = False) -> str:
            if force_refresh:
                self.force_calls += 1
                return f"fresh_tok_{self.force_calls}"
            self.normal_calls += 1
            return "stale_tok"

    class FakeResp:
        def __init__(self, status_code: int, lines: list[bytes] | None = None, text: str = "", headers: dict[str, str] | None = None):
            self.status_code = status_code
            self._lines = lines or []
            self.text = text
            self.headers = headers or {}
            self.closed = False

        def iter_lines(self, decode_unicode: bool = False):
            for ln in self._lines:
                yield ln

        def close(self) -> None:
            self.closed = True

    def _sse(obj: dict[str, Any]) -> bytes:
        return ("data: " + json.dumps(obj)).encode("utf-8")

    # Sequence:
    # 1) HTTP 401 -> must force_refresh token & retry
    # 2) HTTP 200 SSE with functionCall but MISSING finishReason -> must reject as truncated & retry
    # 3) HTTP 200 SSE inline error {"error": {"code": 503}} -> must retry
    # 4) HTTP 200 SSE complete with finishReason="STOP" -> succeed!
    responses = [
        FakeResp(401, text="Unauthorized"),
        FakeResp(
            200,
            lines=[
                _sse(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [{"functionCall": {"id": "c1", "name": "tap", "args": {"x": 1, "y": 2}}}],
                                }
                            }
                        ]
                    }
                )
            ],
        ),
        FakeResp(200, lines=[_sse({"error": {"code": 503, "status": "UNAVAILABLE", "message": "transient"}})]),
        FakeResp(
            200,
            lines=[
                _sse(
                    {
                        "candidates": [
                            {
                                "finishReason": "STOP",
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {
                                            "thoughtSignature": "sig_ok",
                                            "functionCall": {"id": "c1", "name": "tap", "args": {"x": 1, "y": 2}},
                                        }
                                    ],
                                },
                            }
                        ],
                        "usageMetadata": {"promptTokenCount": 50, "cachedContentTokenCount": 20, "candidatesTokenCount": 5},
                    }
                )
            ],
        ),
    ]
    seen_auth: list[str] = []

    class FakeSession:
        def post(self, url: str, headers: dict[str, str], **kwargs: Any) -> FakeResp:
            seen_auth.append(headers["Authorization"])
            return responses.pop(0)

        def close(self) -> None:
            pass

    tm = FakeTokenMgr()
    cli = vc.VertexGemini4Client(
        project="p",
        token_manager=tm,  # type: ignore[arg-type]
        default_max_attempts=6,
        stream=True,
    )
    monkeypatch.setattr(cli, "_session", lambda: FakeSession())

    res = cli.generate(
        contents=[{"role": "user", "parts": [{"text": "hi"}]}],
        tools=[],
        system_instruction="sys",
    )
    assert res["ok"] is True
    assert res["attempts"] == 4
    assert tm.force_calls == 1
    assert seen_auth[0] == "Bearer stale_tok"
    assert seen_auth[1] == "Bearer fresh_tok_1"
    c0 = res["data"]["candidates"][0]
    assert c0["finishReason"] == "STOP"
    assert c0["content"]["parts"][0]["thoughtSignature"] == "sig_ok"


def test_toco_mw_agent_multi_fc_readonly_budget_and_rollback_preserves_ask_resp():
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_mw_agent import TocoMobileWorldAgent

    img = Image.new("RGB", (1080, 2400), (240, 240, 240))

    # 1. Multi-functionCall preserves stored model_parts (incl. thoughtSignature) and pairs 1:1 on next turn
    class MultiFcLLM:
        def __init__(self) -> None:
            self.calls: list[list[dict[str, Any]]] = []

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            self.calls.append(contents)
            if len(self.calls) == 1:
                return {
                    "ok": True,
                    "data": {
                        "usageMetadata": {"promptTokenCount": 100, "cachedContentTokenCount": 40, "candidatesTokenCount": 20},
                        "candidates": [
                            {
                                "finishReason": "STOP",
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {"text": "thinking", "thought": True, "thoughtSignature": "sig_keep_me"},
                                        {"functionCall": {"id": "fc_1", "name": "tap", "args": {"x": 500, "y": 500}}},
                                        {"functionCall": {"id": "fc_2", "name": "swipe", "args": {"direction": "up"}}},
                                    ],
                                },
                            }
                        ],
                    },
                }
            return {
                "ok": True,
                "data": {
                    "usageMetadata": {"promptTokenCount": 120, "cachedContentTokenCount": 60, "candidatesTokenCount": 10},
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"functionCall": {"id": "fc_done", "name": "finish_task", "args": {"status": "completed", "summary": "ok"}}}
                                ],
                            },
                        }
                    ],
                },
            }

    llm1 = MultiFcLLM()
    ag1 = TocoMobileWorldAgent(llm_client=llm1)  # type: ignore[arg-type]
    ag1.initialize("Test multi fc")
    _, a1 = ag1.predict({"screenshot": img})
    assert a1.model_dump(exclude_none=True)["action_type"] == "click"
    _, a2 = ag1.predict({"screenshot": img})
    assert a2.model_dump(exclude_none=True)["action_type"] == "finished"
    # Stored model turn was NOT mutated (still has both functionCalls + thoughtSignature)
    model_turn = llm1.calls[1][1]
    assert len([p for p in model_turn["parts"] if "functionCall" in p]) == 2
    assert model_turn["parts"][0]["thoughtSignature"] == "sig_keep_me"
    # User response turn has 2 paired functionResponses (1st ok=True, 2nd ok=False skipped)
    fr_turn = llm1.calls[1][2]
    assert len(fr_turn["parts"]) == 2
    assert fr_turn["parts"][0]["functionResponse"]["id"] == "fc_1"
    assert fr_turn["parts"][0]["functionResponse"]["response"]["ok"] is True
    assert fr_turn["parts"][1]["functionResponse"]["id"] == "fc_2"
    assert fr_turn["parts"][1]["functionResponse"]["response"]["ok"] is False
    # cached_tokens telemetry accumulated cleanly
    assert ag1._total_cached_tokens == 100
    ag1.done()

    # 2. Read-only budget exhaustion gives clear budget error (NOT "Unknown tool: 'crop_zoom'")
    class RoBudgetLLM:
        def __init__(self) -> None:
            self.n = 0
            self.budget_err = ""

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            self.n += 1
            if self.n <= 7:
                return {
                    "ok": True,
                    "data": {
                        "usageMetadata": {},
                        "candidates": [
                            {
                                "finishReason": "STOP",
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "id": f"cz_{self.n}",
                                                "name": "crop_zoom",
                                                "args": {"x0": 0, "y0": 0, "x1": 500, "y1": 500},
                                            }
                                        }
                                    ],
                                },
                            }
                        ],
                    },
                }
            self.budget_err = contents[-1]["parts"][0]["functionResponse"]["response"]["error"]
            return {
                "ok": True,
                "data": {
                    "usageMetadata": {},
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [{"functionCall": {"id": "w1", "name": "wait", "args": {}}}],
                            },
                        }
                    ],
                },
            }

    llm2 = RoBudgetLLM()
    ag2 = TocoMobileWorldAgent(llm_client=llm2)  # type: ignore[arg-type]
    ag2.initialize("Test ro budget")
    _, act_ro = ag2.predict({"screenshot": img})
    assert act_ro.model_dump(exclude_none=True)["action_type"] == "wait"
    assert "budget exhausted" in llm2.budget_err.lower()
    assert "unknown tool" not in llm2.budget_err.lower()
    ag2.done()

    # 3. Transient LLM error rollback preserves one-shot ask_user_response for the next predict()
    class RollbackAskLLM:
        def __init__(self) -> None:
            self.n = 0
            self.seen_user_resp: str | None = None

        def generate(self, *, contents: Any, tools: Any, system_instruction: str) -> dict[str, Any]:
            self.n += 1
            if self.n == 1:
                return {
                    "ok": True,
                    "data": {
                        "usageMetadata": {},
                        "candidates": [
                            {
                                "finishReason": "STOP",
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {"functionCall": {"id": "ask1", "name": "ask_user", "args": {"question": "Folder?"}}}
                                    ],
                                },
                            }
                        ],
                    },
                }
            if self.n == 2:
                return {"ok": False, "error": "HTTP 429 transient"}
            self.seen_user_resp = contents[-1]["parts"][0]["functionResponse"]["response"].get("user_response")
            return {
                "ok": True,
                "data": {
                    "usageMetadata": {},
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"functionCall": {"id": "fin1", "name": "finish_task", "args": {"status": "completed", "summary": "done"}}}
                                ],
                            },
                        }
                    ],
                },
            }

    llm3 = RollbackAskLLM()
    ag3 = TocoMobileWorldAgent(llm_client=llm3, enable_user_interaction=True)  # type: ignore[arg-type]
    ag3.initialize("Test ask rollback")
    ag3.predict({"screenshot": img})
    # Step 2 receives one-shot ask_user_response, hits transient LLM error -> rolls back & yields wait
    pred_err, act_wait = ag3.predict({"screenshot": img, "ask_user_response": "Secret/Path"})
    assert "[LLM ERROR]" in pred_err
    assert act_wait.model_dump(exclude_none=True)["action_type"] == "wait"
    # Step 3 no longer has ask_user_response in observation, yet buffered reply MUST still be delivered!
    _, act_fin = ag3.predict({"screenshot": img})
    assert act_fin.model_dump(exclude_none=True)["action_type"] == "finished"
    assert llm3.seen_user_resp == "Secret/Path"
    ag3.done()


def test_vertex_client_flex_paygo_headers_and_validation(monkeypatch):
    import json

    pytest.importorskip("requests")
    from benchmarks import vertex_client as vc

    class FakeTokenMgr:
        def get_token(self, *, max_attempts: int = 4, force_refresh: bool = False) -> str:
            return "tok_flex"

    seen_headers: list[dict[str, str]] = []

    class FakeResp:
        def __init__(self, traffic_type: str) -> None:
            self.status_code = 200
            self._line = (
                "data: "
                + json.dumps(
                    {
                        "candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": "ok"}]}}],
                        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 2, "trafficType": traffic_type},
                    }
                )
            ).encode("utf-8")

        def iter_lines(self, decode_unicode: bool = False):
            yield self._line

        def close(self) -> None:
            pass

    class FakeSession:
        def __init__(self, traffic_type: str) -> None:
            self._tt = traffic_type

        def post(self, url: str, headers: dict[str, str], **kwargs: Any) -> FakeResp:
            seen_headers.append(dict(headers))
            return FakeResp(self._tt)

    # 1. Standard mode sends NO shared/flex headers
    cli_std = vc.VertexGemini4Client(project="p", token_manager=FakeTokenMgr(), stream=True)  # type: ignore[arg-type]
    monkeypatch.setattr(cli_std, "_session", lambda: FakeSession("ON_DEMAND"))
    res_std = cli_std.generate(contents=[{"role": "user", "parts": [{"text": "hi"}]}], tools=[], system_instruction="s")
    assert res_std["ok"] is True
    assert res_std["traffic_type"] == "ON_DEMAND"
    assert "X-Vertex-AI-LLM-Request-Type" not in seen_headers[-1]
    assert "X-Vertex-AI-LLM-Shared-Request-Type" not in seen_headers[-1]

    # 2. Flex mode sends exact Vertex Flex PayGo headers & surfaces ON_DEMAND_FLEX
    cli_flex = vc.VertexGemini4Client(
        project="p",
        token_manager=FakeTokenMgr(),  # type: ignore[arg-type]
        shared_request_type="flex",
        stream=True,
    )
    monkeypatch.setattr(cli_flex, "_session", lambda: FakeSession("ON_DEMAND_FLEX"))
    res_flex = cli_flex.generate(contents=[{"role": "user", "parts": [{"text": "hi"}]}], tools=[], system_instruction="s")
    assert res_flex["ok"] is True
    assert res_flex["traffic_type"] == "ON_DEMAND_FLEX"
    assert seen_headers[-1]["X-Vertex-AI-LLM-Request-Type"] == "shared"
    assert seen_headers[-1]["X-Vertex-AI-LLM-Shared-Request-Type"] == "flex"

    # 3. Unknown shared_request_type fails fast
    with pytest.raises(ValueError, match="Unsupported Vertex shared_request_type"):
        vc.VertexGemini4Client(project="p", token_manager=FakeTokenMgr(), shared_request_type="turbo")  # type: ignore[arg-type]


def test_vertex_proxy_fail_closed_and_temp_vertex_isolation(monkeypatch):
    import json

    pytest.importorskip("requests")
    from benchmarks import vertex_client as vc
    from benchmarks.mobileworld import toco_mw_agent as mw
    from toco.core.types import TocoValidationError

    # 1. Reject socks5:// cleanly
    with pytest.raises(ValueError, match="Unsupported Vertex proxy URL scheme"):
        vc._normalize_proxy_url("socks5://127.0.0.1:17893")

    # 2. _TimeoutSession pins trust_env=False and proxies when proxy_url is provided
    proxy = "http://127.0.0.1:17893"
    ts = vc._TimeoutSession(timeout_s=10.0, proxy_url=proxy)
    assert ts.trust_env is False
    assert ts.proxies == {"http": proxy, "https": proxy}

    # 3. Mismatched proxy_url between VertexGemini4Client and VertexTokenManager raises ValueError
    class FakeProxiedTM:
        def __init__(self, p: str) -> None:
            self.proxy_url = p

        def get_token(self, *, max_attempts: int = 4, force_refresh: bool = False) -> str:
            return "tok"

    with pytest.raises(ValueError, match="exact same proxy_url"):
        vc.VertexGemini4Client(project="p", token_manager=FakeProxiedTM(""), proxy_url=proxy)  # type: ignore[arg-type]

    # 4. Matching proxy_url enforces proxies on both session and post() kwargs
    seen_post_kwargs: list[dict[str, Any]] = []

    class FakeResp:
        status_code = 200

        def iter_lines(self, decode_unicode: bool = False):
            yield (
                "data: "
                + json.dumps(
                    {
                        "candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": "ok"}]}}],
                        "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 1},
                    }
                )
            ).encode("utf-8")

        def close(self) -> None:
            pass

    cli = vc.VertexGemini4Client(project="p", token_manager=FakeProxiedTM(proxy), proxy_url=proxy, stream=True)  # type: ignore[arg-type]
    sess = cli._session()
    assert sess.trust_env is False
    assert sess.proxies == {"http": proxy, "https": proxy}
    monkeypatch.setattr(sess, "post", lambda url, **kw: (seen_post_kwargs.append(kw), FakeResp())[1])
    res = cli.generate(contents=[{"role": "user", "parts": [{"text": "hi"}]}], tools=[], system_instruction="s")
    assert res["ok"] is True
    assert seen_post_kwargs[-1]["proxies"] == {"http": proxy, "https": proxy}

    # 5. TEMP_VERTEX_* without TOCO_VERTEX_PROXY_URL MUST fail closed!
    monkeypatch.setenv("TEMP_VERTEX_CREDENTIALS", "/tmp/fake_creds.json")
    monkeypatch.setenv("TEMP_VERTEX_PROJECT_ID", "fake-proj")
    monkeypatch.delenv("TOCO_VERTEX_PROXY_URL", raising=False)
    monkeypatch.delenv("TOCO_ALLOW_DIRECT_TEMP_VERTEX", raising=False)
    with pytest.raises(TocoValidationError, match="requires TOCO_VERTEX_PROXY_URL"):
        mw._get_shared_clients(model_name="gemini-3.5-flash-lite")

    # 6. Partial TEMP_VERTEX_* (credentials without project_id) MUST fail closed!
    monkeypatch.delenv("TEMP_VERTEX_PROJECT_ID", raising=False)
    monkeypatch.setenv("TOCO_VERTEX_PROXY_URL", proxy)
    with pytest.raises(TocoValidationError, match="must be set together"):
        mw._get_shared_clients(model_name="gemini-3.5-flash-lite")


def test_mw_pure_hydrogen_hides_locate_and_documents_run_python_contract():
    pytest.importorskip("requests")
    from benchmarks.mobileworld.toco_mw_agent import build_mw_tool_declarations

    # With locator enabled (default): locate & visual_appearance present
    decls_on = {d["name"]: d for d in build_mw_tool_declarations()[0]["functionDeclarations"]}
    assert "locate" in decls_on
    assert "visual_appearance" in decls_on["tap"]["parameters"]["properties"]

    # Pure-Hydrogen mode (enable_decision_locator=False): locate & Decision-1 params omitted
    decls_off = {
        d["name"]: d
        for d in build_mw_tool_declarations(enable_decision_locator=False)[0]["functionDeclarations"]
    }
    assert "locate" not in decls_off
    for act in ("tap", "double_tap", "long_press"):
        props = decls_off[act]["parameters"]["properties"]
        assert set(props.keys()) == {"x", "y", "coord_frame"}
        assert decls_off[act]["parameters"].get("required") == ["x", "y"]
        assert "Decision-1" not in decls_off[act]["description"]

    # run_python declaration accurately documents outputs and preloaded names
    py_desc = decls_off["run_python"]["description"]
    for token in ("print(...)", "result = ...", "out_img", "`Image`", "sample_hex", "rgb_distance", "norm_to_px", "px_to_norm"):
        assert token in py_desc, f"run_python description missing {token}"
    assert "statistics, PIL, np" not in py_desc



