"""Concurrent AndroidWorld benchmark runner for Toco (Shell B).

Features:
- Generates the full official AndroidWorld 116-task suite ONCE with `--seed 30` so even
  filtered subsets (`--tasks ...`) receive 100% identical official task parameters.
- Dynamic work queue across N parallel headless `-read-only` Pixel 6 API 33 emulators
  (`emulator-5554/grpc 8554`, `emulator-5556/grpc 8556`, ...).
- Shared thread-safe `DecisionKeyPoolGateway` (per-minute free -> paid spillover on 429)
  and shared `VertexTokenManager` (`gemini-4-hydrogen` via GCP ADC).
- Reads secrets directly from `--keys-file` in memory (never exports raw keys to `os.environ`,
  so `android_env` startup logs never leak API keys).
- Incremental JSONL checkpointing (`results.jsonl`), `--resume`, per-task forensic JSON trace,
  and per-task Toco HTML visual report (`report.html`).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time
import traceback
from typing import Any

# Quiet gRPC C-core logs before importing android_world
os.environ.setdefault("GRPC_VERBOSITY", "ERROR")
os.environ.setdefault("GRPC_TRACE", "none")

from absl import logging as absl_logging

from toco.config import TocoSettings
from toco.devices.adb.driver import AdbDriver
from toco.models.gateway import DecisionKeyPoolGateway, GeminiDecisionsGateway
from toco.runtime.controller import TocoRuntime

from benchmarks.androidworld.emulator_bridge import EmulatorGrpcClipboard
from benchmarks.androidworld.vertex_agent import (
    TocoVertexAgent,
    VertexGemini4Client,
    VertexTokenManager,
)

DEFAULT_HARD_TASKS = [
    "OsmAndTrack",
    "MarkorMergeNotes",
    "ExpenseAddMultipleFromGallery",
    "ExpenseAddMultipleFromMarkor",
    "RecipeAddMultipleRecipesFromImage",
    "RecipeAddMultipleRecipesFromMarkor2",
    "RetroSavePlaylist",
    "VlcCreateTwoPlaylists",
]


def _load_env_file_in_memory(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE file without exporting secrets into os.environ."""
    data: dict[str, str] = {}
    if not path.is_file():
        raise FileNotFoundError(f"Keys file not found: {path}")
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def _patch_cached_a11y_apk(cache_path: Path) -> None:
    if not cache_path.is_file():
        return
    from android_env.wrappers import a11y_grpc_wrapper

    blob = cache_path.read_bytes()
    a11y_grpc_wrapper._get_accessibility_forwarder_apk = lambda: blob


def _build_official_tasks(
    *,
    seed: int,
    task_filter: list[str] | None,
) -> list[tuple[str, Any]]:
    from android_world import registry, suite_utils

    reg = registry.TaskRegistry().get_registry(registry.TaskRegistry.ANDROID_WORLD_FAMILY)
    # Always instantiate the FULL 116-task suite with official seed first so random
    # params for every task match official seed=30 regardless of subset filtering!
    full_suite = suite_utils.create_suite(reg, n_task_combinations=1, seed=seed)

    if task_filter:
        unknown = [t for t in task_filter if t not in full_suite]
        if unknown:
            raise ValueError(f"Unknown AndroidWorld task(s): {unknown}")
        ordered_names = list(task_filter)
    else:
        ordered_names = list(full_suite.keys())

    return [(name, full_suite[name][0]) for name in ordered_names]


def _load_completed_tasks(results_jsonl: Path) -> set[str]:
    done: set[str] = set()
    if not results_jsonl.is_file():
        return done
    for line in results_jsonl.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            if row.get("task_name") and row.get("agent_status") != "exception":
                done.add(str(row["task_name"]))
        except ValueError:
            continue
    return done


def _run_worker(
    *,
    worker_idx: int,
    console_port: int,
    grpc_port: int,
    adb_path: str,
    task_queue: "queue.Queue[tuple[str, Any]]",
    output_dir: Path,
    results_jsonl: Path,
    write_lock: threading.Lock,
    llm_client: VertexGemini4Client,
    decision_pool: DecisionKeyPoolGateway,
    keep_recent_images: int,
    export_html: bool,
) -> list[dict[str, Any]]:
    from android_world.env import adb_utils, env_launcher, json_action

    serial = f"emulator-{console_port}"
    worker_results: list[dict[str, Any]] = []

    def _connect_env():
        print(f"[W{worker_idx} {serial}] Connecting AndroidWorld env (grpc={grpc_port})...", flush=True)
        return env_launcher.load_and_setup_env(
            console_port=console_port,
            emulator_setup=False,
            freeze_datetime=True,
            adb_path=adb_path,
            grpc_port=grpc_port,
        )

    env = _connect_env()
    clip_bridge = EmulatorGrpcClipboard(grpc_port=grpc_port)

    try:
        while True:
            try:
                task_name, task = task_queue.get_nowait()
            except queue.Empty:
                break

            task_dir = output_dir / "tasks" / task_name
            task_dir.mkdir(parents=True, exist_ok=True)
            toco_data_dir = task_dir / "toco_data"

            max_action_steps = max(10, int(round(float(task.complexity) * 10)))
            print(
                f"[W{worker_idx} {serial}] START {task_name} "
                f"(complexity={task.complexity}, max_steps={max_action_steps})",
                flush=True,
            )

            t0 = time.perf_counter()
            row: dict[str, Any] = {
                "worker": worker_idx,
                "serial": serial,
                "task_name": task_name,
                "complexity": float(task.complexity),
                "max_action_steps": max_action_steps,
                "goal": str(task.goal),
                "score": 0.0,
                "passed": False,
            }

            rt: TocoRuntime | None = None
            try:
                for init_try in range(2):
                    try:
                        env.reset(go_home=True)
                        task.initialize_task(env)
                        break
                    except Exception as init_exc:
                        if init_try == 0:
                            print(
                                f"[W{worker_idx} {serial}] env init/reset failed for {task_name} "
                                f"({type(init_exc).__name__}: {init_exc}); reconnecting env...",
                                flush=True,
                            )
                            try:
                                env.close()
                            except Exception:
                                pass
                            time.sleep(2.0)
                            env = _connect_env()
                        else:
                            raise
                time.sleep(0.5)

                settings = TocoSettings(
                    data_dir=toco_data_dir,
                    driver="adb",
                    adb_serial=serial,
                    adb_model="sdk_gphone64_x86_64",
                    max_session_steps=0,  # bounded by agent's max_action_steps
                    max_session_cost_usd=5.0,
                    allow_sibling_dev_fallbacks=False,
                )
                driver = AdbDriver(serial=serial, preferred_model="sdk_gphone64_x86_64", bridge=clip_bridge)
                rt = TocoRuntime(
                    settings,
                    driver=driver,
                    decision_client=decision_pool,
                    session_title=f"aw_{task_name}",
                )

                def _open_app(app_name: str) -> dict[str, Any]:
                    launched = adb_utils.launch_app(app_name, env.controller)
                    return {"launched": launched}

                agent = TocoVertexAgent(
                    rt,
                    llm_client,
                    keep_recent_images=keep_recent_images,
                    open_app_fn=_open_app,
                    clipboard_bridge=clip_bridge,
                )
                run_res = agent.run_task(str(task.goal), max_action_steps=max_action_steps)

                if run_res.answer is not None:
                    env.execute_action(
                        json_action.JSONAction(action_type=json_action.ANSWER, text=run_res.answer)
                    )

                raw_score = float(task.is_successful(env))
                # Strict official suite_utils.py:261 parity: agent must call done within step budget.
                effective_score = raw_score if run_res.finished else 0.0
                passed = bool(effective_score >= 1.0 - 1e-6)

                row.update(
                    {
                        "score": effective_score,
                        "raw_env_score": raw_score,
                        "passed": passed,
                        "agent_status": run_res.status,
                        "finished": run_res.finished,
                        "answer": run_res.answer,
                        "summary": run_res.summary,
                        "action_steps": run_res.action_steps,
                        "llm_turns": run_res.llm_turns,
                        "elapsed_s": round(time.perf_counter() - t0, 2),
                        "agent_elapsed_s": run_res.elapsed_s,
                        "prompt_tokens": run_res.prompt_tokens,
                        "output_tokens": run_res.output_tokens,
                        "thought_tokens": run_res.thought_tokens,
                        "decision_calls": run_res.decision_calls,
                        "decision_cost_usd": run_res.decision_cost_usd,
                        "error": run_res.error,
                    }
                )

                (task_dir / "trace.json").write_text(
                    json.dumps(
                        {"meta": row, "trace": run_res.trace},
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                if export_html:
                    try:
                        rt.export_report(task_dir / "report.html")
                    except Exception:
                        pass
            except Exception as exc:
                row["agent_status"] = "exception"
                row["error"] = f"{type(exc).__name__}: {exc}"
                row["traceback"] = traceback.format_exc(limit=8)
                row["elapsed_s"] = round(time.perf_counter() - t0, 2)
                (task_dir / "error.txt").write_text(row["traceback"], encoding="utf-8")
            finally:
                if rt is not None:
                    try:
                        rt.close()
                    except Exception:
                        pass
                try:
                    task.tear_down(env)
                except Exception:
                    pass
                try:
                    env.reset(go_home=True)
                except Exception:
                    pass

            with write_lock:
                with results_jsonl.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            worker_results.append(row)

            verdict = "PASS" if row["passed"] else "FAIL"
            print(
                f"[W{worker_idx} {serial}] {verdict} {task_name} | score={row['score']:.2f} "
                f"| steps={row.get('action_steps', 0)}/{max_action_steps} "
                f"| turns={row.get('llm_turns', 0)} | {row.get('elapsed_s', 0):.1f}s "
                f"| d1_calls={row.get('decision_calls', 0)} | status={row.get('agent_status')}",
                flush=True,
            )
            task_queue.task_done()
    finally:
        clip_bridge.close()
        try:
            env.close()
        except Exception:
            pass

    return worker_results


def main() -> int:
    parser = argparse.ArgumentParser(description="Run AndroidWorld tasks with Toco + Vertex gemini-4-hydrogen.")
    parser.add_argument(
        "--tasks",
        type=str,
        default=",".join(DEFAULT_HARD_TASKS),
        help="Comma-separated task names, or 'ALL' for all 116 official tasks.",
    )
    parser.add_argument("--workers", type=int, default=4, help="Number of parallel emulators (ports 5554, 5556, ...).")
    parser.add_argument("--base-console-port", type=int, default=5554)
    parser.add_argument("--base-grpc-port", type=int, default=8554)
    parser.add_argument("--seed", type=int, default=30, help="Official AndroidWorld suite seed (default 30).")
    parser.add_argument("--thinking-level", type=str, default="MEDIUM", choices=["LOW", "MEDIUM", "HIGH"])
    parser.add_argument("--model", type=str, default="gemini-4-hydrogen")
    parser.add_argument("--keep-recent-images", type=int, default=6)
    parser.add_argument("--keys-file", type=Path, default=Path("/work/androidworld/.private/keys.env"))
    parser.add_argument("--adb-path", type=str, default="/work/androidworld/android_sdk/platform-tools/adb")
    parser.add_argument(
        "--a11y-apk-cache",
        type=Path,
        default=Path("/work/androidworld/cache/2024.05.13-accessibility_forwarder.apk"),
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--resume", action="store_true", help="Skip tasks already logged in results.jsonl.")
    parser.add_argument("--no-html", action="store_true", help="Skip generating per-task HTML report.")
    args = parser.parse_args()

    absl_logging.set_verbosity(absl_logging.WARNING)
    _patch_cached_a11y_apk(args.a11y_apk_cache)

    keys = _load_env_file_in_memory(args.keys_file)
    gcp_project = keys["GOOGLE_CLOUD_PROJECT"]
    gcp_location = keys.get("GOOGLE_CLOUD_LOCATION", "global")
    gcp_adc = keys["GOOGLE_APPLICATION_CREDENTIALS"]
    free_key = keys["GEMINI_DECISION_FREE_KEY"]
    paid_key = keys["GEMINI_DECISION_PAID_KEY"]

    # Shared dual-key Decision-1 priority pool (free per minute -> zero-wait spillover to paid on 429)
    primary_gw = GeminiDecisionsGateway(free_key, key_source="keys.env:free", max_rpm=120)
    fallback_gw = GeminiDecisionsGateway(paid_key, key_source="keys.env:paid", max_rpm=600)
    decision_pool = DecisionKeyPoolGateway(primary_gw, fallback_gw)

    token_mgr = VertexTokenManager(credentials_file=gcp_adc)
    llm_client = VertexGemini4Client(
        project=gcp_project,
        token_manager=token_mgr,
        model=args.model,
        location=gcp_location,
        thinking_level=args.thinking_level,
    )

    task_filter = None if args.tasks.strip().upper() == "ALL" else [t.strip() for t in args.tasks.split(",") if t.strip()]
    all_tasks = _build_official_tasks(seed=args.seed, task_filter=task_filter)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    results_jsonl = args.output_dir / "results.jsonl"
    completed = _load_completed_tasks(results_jsonl) if args.resume else set()

    pending = [(name, task) for name, task in all_tasks if name not in completed]
    print(
        f"=== AndroidWorld Toco Runner ===\n"
        f"Model: {args.model} (Vertex {gcp_location}, thinking={args.thinking_level})\n"
        f"Seed: {args.seed} | Total selected: {len(all_tasks)} | Resumed done: {len(completed)} | Pending: {len(pending)}\n"
        f"Workers: {min(args.workers, max(1, len(pending)))} | Output: {args.output_dir}",
        flush=True,
    )

    if not pending:
        print("Nothing pending to run.", flush=True)
        return 0

    task_q: "queue.Queue[tuple[str, Any]]" = queue.Queue()
    for item in pending:
        task_q.put(item)

    n_workers = min(max(1, args.workers), len(pending))
    write_lock = threading.Lock()
    t_wall = time.perf_counter()

    with concurrent.futures.ThreadPoolExecutor(max_workers=n_workers) as pool:
        futs = [
            pool.submit(
                _run_worker,
                worker_idx=i,
                console_port=args.base_console_port + i * 2,
                grpc_port=args.base_grpc_port + i * 2,
                adb_path=args.adb_path,
                task_queue=task_q,
                output_dir=args.output_dir,
                results_jsonl=results_jsonl,
                write_lock=write_lock,
                llm_client=llm_client,
                decision_pool=decision_pool,
                keep_recent_images=args.keep_recent_images,
                export_html=not args.no_html,
            )
            for i in range(n_workers)
        ]
        for f in futs:
            f.result()

    # Load all results (including resumed), deduplicating by task_name (latest wins)
    dedup: dict[str, dict[str, Any]] = {}
    for line in results_jsonl.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            if r.get("task_name"):
                dedup[str(r["task_name"])] = r
    rows: list[dict[str, Any]] = list(dedup.values())
    passed_cnt = sum(1 for r in rows if r.get("passed"))
    mean_score = sum(float(r.get("score", 0.0)) for r in rows) / max(1, len(rows))
    wall_s = round(time.perf_counter() - t_wall, 1)
    summary = {
        "model": args.model,
        "thinking_level": args.thinking_level,
        "seed": args.seed,
        "workers": n_workers,
        "total_tasks": len(rows),
        "passed": passed_cnt,
        "pass_rate": round(passed_cnt / max(1, len(rows)), 4),
        "mean_score": round(mean_score, 4),
        "wall_time_s": wall_s,
        "decision_pool_stats": decision_pool.stats(),
        "total_prompt_tokens": sum(int(r.get("prompt_tokens", 0)) for r in rows),
        "total_output_tokens": sum(int(r.get("output_tokens", 0)) for r in rows),
        "total_thought_tokens": sum(int(r.get("thought_tokens", 0)) for r in rows),
        "total_decision_cost_usd": round(sum(float(r.get("decision_cost_usd", 0.0)) for r in rows), 6),
        "tasks": [
            {
                "task_name": r["task_name"],
                "complexity": r.get("complexity"),
                "passed": r.get("passed"),
                "score": r.get("score"),
                "action_steps": r.get("action_steps"),
                "max_action_steps": r.get("max_action_steps"),
                "elapsed_s": r.get("elapsed_s"),
                "agent_status": r.get("agent_status"),
                "decision_calls": r.get("decision_calls"),
                "error": r.get("error"),
            }
            for r in rows
        ],
    }
    (args.output_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print("\n================ FINAL SUMMARY ================", flush=True)
    print(
        f"PASS: {passed_cnt}/{len(rows)} ({summary['pass_rate']*100:.1f}%) | "
        f"Wall time: {wall_s}s | Decision-1 pool: {summary['decision_pool_stats']}",
        flush=True,
    )
    for t in summary["tasks"]:
        mark = "PASS" if t["passed"] else "FAIL"
        print(
            f"  [{mark}] {t['task_name']:38s} c={t['complexity']:4.1f} "
            f"steps={str(t['action_steps']):>3s}/{t['max_action_steps']:<3d} "
            f"time={t['elapsed_s']:5.1f}s d1={t['decision_calls']} status={t['agent_status']}",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
