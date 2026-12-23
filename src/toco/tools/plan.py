"""Declarative multi-step playbook & visual feedback runner (`run_plan`).

Lets the upper L3 planner compile mature roadbooks, conditional scroll-search loops,
temporary Decision-1 visual feedback routers (`branch`), pre-tap target verification
(`verify_target`), and post-action visual audits (`expect`) into a single guarded execution
that immediately brakes and returns a keyframe collage + live frame + `run_id` upon any anomaly.
"""
from __future__ import annotations

import time
from typing import Any

from toco.core.types import A3Spec, Locator, ResultEnvelope, TocoError, TocoValidationError
from toco.devices.base import DeviceDriver, DeviceGate
from toco.models.gateway import DecisionClient
from toco.storage.media import FrameCache, MediaStore, build_keyframe_collage
from toco.tools.actions import ActionTools
from toco.tools.judge import ask_decision
from toco.tools.readonly import ReadonlyTools
from toco.tools.recorder import RunRecorder

MAX_BRANCH_DEPTH = 2


FLAT_LOCATOR_KEYS = (
    "visual_appearance",
    "relative_anchor",
    "click_target_hint",
    "instruction",
    "x",
    "y",
    "kind",
    "ocr_text",
)


def _coerce_locator(raw: Any) -> Locator:
    if isinstance(raw, Locator):
        return raw
    if not isinstance(raw, dict):
        raise TocoValidationError(f"Invalid locator payload: {raw!r}")
    data = {k: v for k, v in raw.items() if v is not None}
    if "a3" in data and isinstance(data["a3"], dict):
        data["a3"] = A3Spec(**data["a3"])
    elif any(k in data for k in ("visual_appearance", "relative_anchor", "click_target_hint")):
        a3_fields = {
            k: data.pop(k)
            for k in ("visual_appearance", "relative_anchor", "click_target_hint")
            if k in data
        }
        data["a3"] = A3Spec(**a3_fields)
        data.setdefault("kind", "vision")
    elif "x" in data and "y" in data and "kind" not in data:
        data["kind"] = "coord"
    elif "instruction" in data and "kind" not in data:
        data["kind"] = "vision"
    return Locator(**data)


def _extract_locator(a: dict[str, Any], *, key: str = "locator", required: bool = True) -> Locator | None:
    """Accept BOTH nested `locator: {...}` AND flat MCP-style args (`visual_appearance`, `x`, `y`, etc.)."""
    if key in a and a[key] is not None:
        return _coerce_locator(a.pop(key))
    a.pop(key, None)
    flat = {k: a.pop(k) for k in FLAT_LOCATOR_KEYS if k in a and a[k] is not None}
    for k in FLAT_LOCATOR_KEYS:
        a.pop(k, None)
    if flat:
        return _coerce_locator(flat)
    if required:
        raise TocoValidationError(
            f"Missing target locator: provide `{key}` or flat fields (`visual_appearance`/`relative_anchor` or `x`/`y`)"
        )
    return None


class PlanRunner:
    """Deterministic local executor driven by declarative steps + Decision-1 visual guards."""

    def __init__(
        self,
        *,
        actions: ActionTools,
        readonly: ReadonlyTools,
        driver: DeviceDriver,
        gate: DeviceGate,
        media: MediaStore,
        recorder: RunRecorder,
        decision_client: DecisionClient,
        decision_model: str = "gemini-decision-1",
        frame_cache: FrameCache | None = None,
    ):
        self.actions = actions
        self.readonly = readonly
        self.driver = driver
        self.gate = gate
        self.media = media
        self.recorder = recorder
        self.decision_client = decision_client
        self.decision_model = decision_model
        self.frame_cache = frame_cache

    def run_plan(
        self,
        steps: list[dict[str, Any]],
        *,
        name: str = "plan",
        stop_on_error: bool = True,
        build_collage_summary: bool = True,
    ) -> ResultEnvelope:
        """Execute declarative `steps` (`do` / `repeat_until` / `branch` / `assert`) with visual audits."""
        t0 = time.perf_counter()
        if not steps:
            raise TocoValidationError("run_plan requires a non-empty list of steps")

        with self.recorder.span(
            kind="tool",
            name="run_plan",
            input_data={"name": name, "step_count": len(steps), "stop_on_error": stop_on_error},
        ) as sp:
            ctx: dict[str, Any] = {
                "active_touch_id": (self.driver.active_touch() or {}).get("touch_id"),
                "keyframes": [],  # list[tuple[media_id, label]]
                "step_logs": [],
                "completed_steps": 0,
                "total_cost_usd": 0.0,
                "last_media_id": None,
                "last_path": None,
                "stopped": False,
                "stop_reason": None,
                "stop_detail": None,
                "stopped_at": None,
            }
            try:
                self._exec_steps(steps, ctx=ctx, prefix="", depth=0, stop_on_error=stop_on_error)
            except TocoError as exc:
                ctx["stopped"] = True
                ctx["stop_reason"] = exc.error_code
                ctx["stop_detail"] = str(exc)
            except (KeyError, TypeError, ValueError) as exc:
                ctx["stopped"] = True
                ctx["stop_reason"] = "validation_error"
                ctx["stop_detail"] = f"Invalid step arguments: {type(exc).__name__}: {exc}"

            # Build compact keyframe collage for clean low-context rollup back to L3
            collage_id: str | None = None
            collage_path: str | None = None
            if build_collage_summary and ctx["keyframes"]:
                # Deduplicate consecutive identical media_ids while keeping crisp labels
                dedup_ids: list[str] = []
                dedup_labels: list[str] = []
                for mid, lbl in ctx["keyframes"]:
                    if dedup_ids and dedup_ids[-1] == mid:
                        dedup_labels[-1] = lbl
                    else:
                        dedup_ids.append(mid)
                        dedup_labels.append(lbl)
                frames = [
                    (self.media.load_image(m), lbl)
                    for m, lbl in zip(dedup_ids[-12:], dedup_labels[-12:])
                ]
                col_img = build_keyframe_collage(frames, cols=3)
                collage_id, cpath, _ = self.media.save_image(col_img, tag="plan_collage")
                collage_path = str(cpath)

            active_now = self.driver.active_touch()
            ok = not ctx["stopped"]
            status = "ok" if ok else ("not_found" if ctx["stop_reason"] in ("audit_failed", "bailout", "repeat_timeout", "target_not_found", "target_verification_failed") else "error")

            if ok:
                summary = f"路书「{name}」全部 {ctx['completed_steps']} 步执行并通过审计"
                if active_now is not None:
                    summary += f"（手指仍保持按压 touch_id={active_now['touch_id']}，等待上层确认后 touch_up）"
            else:
                summary = (
                    f"路书「{name}」在第 {ctx['stopped_at'] or '?'} 步刹车交权"
                    f"（reason={ctx['stop_reason']}：{ctx['stop_detail']}）"
                )

            data = {
                "name": name,
                "completed_steps": ctx["completed_steps"],
                "stopped": ctx["stopped"],
                "stopped_at": ctx["stopped_at"],
                "stop_reason": ctx["stop_reason"],
                "stop_detail": ctx["stop_detail"],
                "finger_held": active_now is not None,
                "active_touch_id": active_now["touch_id"] if active_now else None,
                "total_cost_usd": round(float(ctx["total_cost_usd"]), 6),
                "collage_media_id": collage_id,
                "collage_path": collage_path,
                "step_logs": ctx["step_logs"],
            }
            env = ResultEnvelope(
                ok=ok,
                status=status,  # type: ignore[arg-type]
                run_id=sp.run_id,
                tool="run_plan",
                error_code=None if ok else str(ctx["stop_reason"] or "plan_stopped"),
                summary=summary,
                data=data,
                screenshot_id=ctx["last_media_id"] or collage_id,
                screenshot_path=ctx["last_path"] or collage_path,
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
            sp.status = status
            sp.summary = summary
            sp.output = data
            arts: dict[str, str] = {}
            if ctx["last_media_id"]:
                arts["screenshot_id"] = ctx["last_media_id"]
            if collage_id:
                arts["collage_id"] = collage_id
            sp.artifacts = arts
            return env

    def _capture_live_for_judge(self, tag: str, *, allow_reuse: bool = True) -> tuple[Any, str, str]:
        if allow_reuse and self.frame_cache is not None:
            cached = self.frame_cache.get_if_fresh()
            if cached is not None:
                img, snap = cached
                return img, snap.media_id, snap.image_path
        with self.gate.acquire(reason=f"plan_{tag}"):
            img = self.driver.screenshot()
        mid, p, _ = self.media.save_image(img, tag=tag)
        return img, mid, str(p)

    def _exec_steps(
        self,
        steps: list[dict[str, Any]],
        *,
        ctx: dict[str, Any],
        prefix: str,
        depth: int,
        stop_on_error: bool,
    ) -> None:
        for idx, raw_step in enumerate(steps, start=1):
            if ctx["stopped"]:
                return
            step_label = f"{prefix}{idx}"
            op = str(raw_step.get("op", "do")).strip().lower()
            if op == "do":
                self._exec_do(raw_step, ctx=ctx, step_label=step_label, stop_on_error=stop_on_error)
            elif op == "repeat_until":
                self._exec_repeat_until(raw_step, ctx=ctx, step_label=step_label, stop_on_error=stop_on_error)
            elif op == "branch":
                self._exec_branch(raw_step, ctx=ctx, step_label=step_label, depth=depth, stop_on_error=stop_on_error)
            elif op == "assert":
                self._exec_assert(raw_step, ctx=ctx, step_label=step_label)
            else:
                raise TocoValidationError(f"Unsupported run_plan op {op!r} at step {step_label}")

    def _invoke_action(self, action: str, args: dict[str, Any], ctx: dict[str, Any]) -> ResultEnvelope:
        a = dict(args or {})
        act = action.strip().lower()

        if act == "observe":
            return self.readonly.observe()
        if act == "tap":
            loc = _extract_locator(a, key="locator", required=True)
            assert loc is not None
            return self.actions.tap(loc, **a)
        if act == "long_press":
            loc = _extract_locator(a, key="locator", required=True)
            assert loc is not None
            return self.actions.long_press(loc, **a)
        if act == "swipe":
            return self.actions.swipe(**a)
        if act == "type_text":
            text = str(a.pop("text"))
            loc = _extract_locator(a, key="locator", required=False)
            return self.actions.type_text(text, locator=loc, **a)
        if act == "press_key":
            key = str(a.pop("key"))
            return self.actions.press_key(key, **a)
        if act == "wait":
            return self.actions.wait(**a)
        if act == "touch_down":
            loc = _extract_locator(a, key="locator", required=True)
            assert loc is not None
            env = self.actions.touch_down(loc, **a)
            if env.ok and env.data.get("touch_id"):
                ctx["active_touch_id"] = env.data["touch_id"]
            return env
        if act == "touch_move":
            tid = a.pop("touch_id", None) or ctx.get("active_touch_id")
            if not tid:
                raise TocoValidationError("touch_move inside run_plan requires an active touch_id")
            loc = _extract_locator(a, key="locator", required=False)
            toward_raw = a.pop("toward", None) or a.pop("toward_norm", None)
            toward = _coerce_locator(toward_raw) if isinstance(toward_raw, dict) else toward_raw
            return self.actions.touch_move(tid, locator=loc, toward=toward, **a)
        if act == "move_until":
            tid = a.pop("touch_id", None) or ctx.get("active_touch_id")
            if not tid:
                raise TocoValidationError("move_until inside run_plan requires an active touch_id")
            goal = str(a.pop("goal"))
            tloc = _extract_locator(a, key="target_locator", required=False)
            env = self.actions.move_until(tid, goal, target_locator=tloc, **a)
            if env.data.get("released"):
                ctx["active_touch_id"] = None
            return env
        if act == "touch_up":
            tid = a.pop("touch_id", None) or ctx.get("active_touch_id")
            env = self.actions.touch_up(tid, **a)
            if env.ok:
                ctx["active_touch_id"] = None
            return env
        raise TocoValidationError(f"Unsupported action {action!r} inside run_plan")

    def _accumulate_env_cost(self, env: ResultEnvelope, ctx: dict[str, Any]) -> None:
        d = env.data or {}
        for key in ("locate_cost_usd", "total_cost_usd", "cost_usd"):
            val = d.get(key)
            if isinstance(val, (int, float)):
                ctx["total_cost_usd"] += float(val)
                break

    def _exec_do(
        self,
        step: dict[str, Any],
        *,
        ctx: dict[str, Any],
        step_label: str,
        stop_on_error: bool,
    ) -> None:
        action = str(step.get("action", "")).strip()
        args = dict(step.get("args") or {})
        if step.get("verify_target") is not None and action == "tap":
            args.setdefault("verify_target", bool(step["verify_target"]))
        if step.get("verify_threshold") is not None and action == "tap":
            args.setdefault("verify_threshold", float(step["verify_threshold"]))

        env = self._invoke_action(action, args, ctx)
        self._accumulate_env_cost(env, ctx)
        if env.screenshot_id:
            ctx["last_media_id"] = env.screenshot_id
            ctx["last_path"] = env.screenshot_path
            ctx["keyframes"].append((env.screenshot_id, f"S{step_label} {action}"))

        entry: dict[str, Any] = {
            "step": step_label,
            "op": "do",
            "action": action,
            "ok": env.ok,
            "run_id": env.run_id,
            "summary": env.summary,
        }

        if not env.ok:
            ctx["step_logs"].append(entry)
            if stop_on_error:
                ctx["stopped"] = True
                ctx["stopped_at"] = step_label
                ctx["stop_reason"] = env.error_code or "action_failed"
                ctx["stop_detail"] = env.summary
            return

        # Optional post-action visual audit (`expect`)
        expect = step.get("expect")
        if expect and str(expect).strip():
            expect_text = str(expect).strip()
            expect_box = step.get("expect_box_norm")
            expect_thr = float(step.get("expect_threshold", 0.65))
            img = self.media.load_image(env.screenshot_id) if env.screenshot_id else self._capture_live_for_judge("audit")[0]
            with self.recorder.span(
                kind="substep",
                name=f"plan.step_{step_label}.audit",
                input_data={"expect": expect_text, "threshold": expect_thr},
            ) as asp:
                audit = ask_decision(
                    self.decision_client,
                    img,
                    question=f"执行动作「{action}」后的事后审计：请严格判断当前画面是否满足预期状态——{expect_text}",
                    watch_box_norm=expect_box,
                    threshold=expect_thr,
                    model=self.decision_model,
                    recorder=self.recorder,
                )
                ctx["total_cost_usd"] += float(audit.get("cost_usd", 0.0))
                passed = bool(audit["api_ok"] and audit.get("yes"))
                asp.status = "ok" if passed else "not_found"
                asp.summary = f"事后审计{'通过' if passed else '未通过'} (score={audit.get('score')}, thr={expect_thr})"
                asp.output = audit
                if env.screenshot_id:
                    asp.artifacts = {"screenshot_id": env.screenshot_id}

            entry["audit"] = {"expect": expect_text, "passed": passed, "score": audit.get("score")}
            if not passed:
                if env.screenshot_id:
                    ctx["keyframes"][-1] = (env.screenshot_id, f"S{step_label} 审计刹车!")
                ctx["step_logs"].append(entry)
                ctx["stopped"] = True
                ctx["stopped_at"] = step_label
                ctx["stop_reason"] = "audit_failed"
                ctx["stop_detail"] = f"预期「{expect_text}」未满足 (score={audit.get('score')} < {expect_thr})"
                return

        ctx["completed_steps"] += 1
        ctx["step_logs"].append(entry)

    def _exec_repeat_until(
        self,
        step: dict[str, Any],
        *,
        ctx: dict[str, Any],
        step_label: str,
        stop_on_error: bool,
    ) -> None:
        until_text = str(step.get("until", "")).strip()
        if not until_text:
            raise TocoValidationError(f"repeat_until at step {step_label} requires `until` condition")
        until_box = step.get("until_box_norm")
        until_thr = float(step.get("until_threshold", 0.65))
        max_iters = max(1, min(15, int(step.get("max_iters", 6))))
        do_spec = step.get("do") or {}
        action = str(do_spec.get("action", "")).strip()
        args = dict(do_spec.get("args") or {})
        if not action:
            raise TocoValidationError(f"repeat_until at step {step_label} requires `do.action`")

        with self.recorder.span(
            kind="substep",
            name=f"plan.step_{step_label}.repeat_until",
            input_data={"until": until_text, "action": action, "max_iters": max_iters},
        ) as rsp:
            iters_done = 0
            satisfied = False
            last_score: float | None = None

            for it in range(0, max_iters + 1):
                img, mid, mpath = self._capture_live_for_judge(f"rep_{step_label}_{it}")
                ctx["last_media_id"] = mid
                ctx["last_path"] = mpath
                chk = ask_decision(
                    self.decision_client,
                    img,
                    question=f"循环终止条件核查：请判断当前画面是否已经满足——{until_text}",
                    watch_box_norm=until_box,
                    threshold=until_thr,
                    model=self.decision_model,
                    recorder=self.recorder,
                )
                ctx["total_cost_usd"] += float(chk.get("cost_usd", 0.0))
                last_score = chk.get("score")
                if chk["api_ok"] and chk.get("yes"):
                    satisfied = True
                    ctx["keyframes"].append((mid, f"S{step_label} 命中(第{it}轮)"))
                    break
                if it == max_iters:
                    ctx["keyframes"].append((mid, f"S{step_label} 循环超时"))
                    break

                env = self._invoke_action(action, args, ctx)
                self._accumulate_env_cost(env, ctx)
                iters_done += 1
                if env.screenshot_id:
                    ctx["last_media_id"] = env.screenshot_id
                    ctx["last_path"] = env.screenshot_path
                if not env.ok and stop_on_error:
                    rsp.status = "error"
                    rsp.summary = f"repeat_until 第 {iters_done} 次动作失败：{env.summary}"
                    ctx["step_logs"].append({"step": step_label, "op": "repeat_until", "ok": False, "iters": iters_done, "error": env.summary})
                    ctx["stopped"] = True
                    ctx["stopped_at"] = step_label
                    ctx["stop_reason"] = env.error_code or "action_failed"
                    ctx["stop_detail"] = env.summary
                    return

            rsp.status = "ok" if satisfied else "not_found"
            rsp.summary = (
                f"循环 {iters_done} 次后满足「{until_text}」(score={last_score})"
                if satisfied
                else f"循环达上限 {max_iters} 次仍未满足「{until_text}」(last_score={last_score})"
            )
            rsp.output = {"satisfied": satisfied, "iters": iters_done, "last_score": last_score}

        ctx["step_logs"].append(
            {
                "step": step_label,
                "op": "repeat_until",
                "until": until_text,
                "ok": satisfied,
                "iters": iters_done,
                "last_score": last_score,
            }
        )
        if not satisfied:
            ctx["stopped"] = True
            ctx["stopped_at"] = step_label
            ctx["stop_reason"] = "repeat_timeout"
            ctx["stop_detail"] = f"循环 {max_iters} 次仍未出现「{until_text}」(last_score={last_score})"
            return
        ctx["completed_steps"] += 1

    def _exec_branch(
        self,
        step: dict[str, Any],
        *,
        ctx: dict[str, Any],
        step_label: str,
        depth: int,
        stop_on_error: bool,
    ) -> None:
        if depth >= MAX_BRANCH_DEPTH:
            raise TocoValidationError(f"branch nesting exceeded max depth ({MAX_BRANCH_DEPTH}) at step {step_label}")
        prompt = str(step.get("prompt", "请判断当前画面属于哪种情况？")).strip()
        cases = step.get("cases") or {}
        if not isinstance(cases, dict) or not cases:
            raise TocoValidationError(f"branch at step {step_label} requires non-empty `cases` dict")
        watch_box = step.get("watch_box_norm")

        choices: dict[str, str] = {}
        for k, spec in cases.items():
            if not isinstance(spec, dict) or not spec.get("when"):
                raise TocoValidationError(f"branch case {k!r} at step {step_label} requires `when` description")
            choices[str(k)] = str(spec["when"])

        img, mid, mpath = self._capture_live_for_judge(f"br_{step_label}")
        ctx["last_media_id"] = mid
        ctx["last_path"] = mpath

        with self.recorder.span(
            kind="substep",
            name=f"plan.step_{step_label}.branch",
            input_data={"prompt": prompt, "cases": list(choices.keys())},
        ) as bsp:
            dec = ask_decision(
                self.decision_client,
                img,
                question=prompt,
                choices=choices,
                watch_box_norm=watch_box,
                model=self.decision_model,
                recorder=self.recorder,
            )
            ctx["total_cost_usd"] += float(dec.get("cost_usd", 0.0))
            picked = dec.get("choice")
            bsp.status = "ok" if (dec["api_ok"] and picked in cases) else "error"
            bsp.summary = f"分支路由 -> {picked} (conf={dec.get('confidence')})"
            bsp.output = dec
            bsp.artifacts = {"screenshot_id": mid}

        if not dec["api_ok"] or picked not in cases:
            ctx["stopped"] = True
            ctx["stopped_at"] = step_label
            ctx["stop_reason"] = "branch_decision_error"
            ctx["stop_detail"] = f"视觉路由失败：{dec}"
            return

        ctx["keyframes"].append((mid, f"S{step_label} 分支:{picked}"))
        chosen_spec = cases[picked]
        then_action = chosen_spec.get("then", [])
        ctx["step_logs"].append(
            {
                "step": step_label,
                "op": "branch",
                "choice": picked,
                "confidence": dec.get("confidence"),
                "then_kind": "bailout" if then_action == "bailout" else f"steps({len(then_action) if isinstance(then_action, list) else 0})",
            }
        )

        if then_action == "bailout":
            ctx["stopped"] = True
            ctx["stopped_at"] = step_label
            ctx["stop_reason"] = "bailout"
            ctx["stop_detail"] = f"命中分支「{picked}」（{choices[picked]}），按约定立即交回主模型"
            return

        ctx["completed_steps"] += 1
        if isinstance(then_action, list) and then_action:
            self._exec_steps(
                then_action,
                ctx=ctx,
                prefix=f"{step_label}.{picked}.",
                depth=depth + 1,
                stop_on_error=stop_on_error,
            )

    def _exec_assert(
        self,
        step: dict[str, Any],
        *,
        ctx: dict[str, Any],
        step_label: str,
    ) -> None:
        expect_text = str(step.get("expect", "")).strip()
        if not expect_text:
            raise TocoValidationError(f"assert at step {step_label} requires `expect`")
        watch_box = step.get("watch_box_norm")
        thr = float(step.get("threshold", 0.65))
        img, mid, mpath = self._capture_live_for_judge(f"assert_{step_label}")
        ctx["last_media_id"] = mid
        ctx["last_path"] = mpath

        with self.recorder.span(
            kind="substep",
            name=f"plan.step_{step_label}.assert",
            input_data={"expect": expect_text, "threshold": thr},
        ) as asp:
            res = ask_decision(
                self.decision_client,
                img,
                question=f"画面检查点核验：请严格判断当前画面是否满足——{expect_text}",
                watch_box_norm=watch_box,
                threshold=thr,
                model=self.decision_model,
                recorder=self.recorder,
            )
            ctx["total_cost_usd"] += float(res.get("cost_usd", 0.0))
            passed = bool(res["api_ok"] and res.get("yes"))
            asp.status = "ok" if passed else "not_found"
            asp.summary = f"检查点{'通过' if passed else '未通过'} (score={res.get('score')}, thr={thr})"
            asp.output = res
            asp.artifacts = {"screenshot_id": mid}

        ctx["keyframes"].append((mid, f"S{step_label} {'检查通过' if passed else '检查失败!'}"))
        ctx["step_logs"].append(
            {
                "step": step_label,
                "op": "assert",
                "expect": expect_text,
                "ok": passed,
                "score": res.get("score"),
            }
        )
        if not passed:
            ctx["stopped"] = True
            ctx["stopped_at"] = step_label
            ctx["stop_reason"] = "audit_failed"
            ctx["stop_detail"] = f"检查点「{expect_text}」未满足 (score={res.get('score')} < {thr})"
            return
        ctx["completed_steps"] += 1
