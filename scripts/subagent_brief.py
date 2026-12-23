#!/usr/bin/env python3
"""Out-of-process CLI & Antigravity Stop Hook for subagent transcript briefing.

Usage (on-demand CLI):
    python3 scripts/subagent_brief.py --conversation-id <cid> [--since-step 0] [--max-actions 30]
    python3 scripts/subagent_brief.py --transcript /path/to/transcript.jsonl --format json

Usage (Antigravity `Stop` hook in hooks.json):
    python3 scripts/subagent_brief.py --hook-stop
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_MOD_PATH = REPO_ROOT / "src" / "toco" / "tools" / "transcript_brief.py"
_spec = importlib.util.spec_from_file_location("toco_transcript_brief", _MOD_PATH)
assert _spec and _spec.loader
_tb = importlib.util.module_from_spec(_spec)
sys.modules["toco_transcript_brief"] = _tb
_spec.loader.exec_module(_tb)

DEFAULT_BRAIN_ROOT = _tb.DEFAULT_BRAIN_ROOT
parse_transcript_brief = _tb.parse_transcript_brief
render_markdown = _tb.render_markdown
resolve_transcript_path = _tb.resolve_transcript_path


def _run_hook_stop(
    *,
    brain_root: Path = DEFAULT_BRAIN_ROOT,
    max_actions: int = 60,
    include_git_diff: bool = False,
) -> int:
    """Antigravity Stop hook entry point.

    Reads camelCase JSON from stdin, writes a compact Markdown brief only for
    subagent conversations (detected via row-0 `sender=<parentId>`), and emits
    strict protojson `{}` on stdout so the stop lifecycle is never blocked.
    """
    raw = sys.stdin.read().strip()
    if not raw:
        sys.stdout.write("{}\n")
        return 0
    try:
        payload = json.loads(raw)
    except Exception:
        sys.stdout.write("{}\n")
        return 0

    transcript_path = payload.get("transcriptPath")
    conv_id = payload.get("conversationId")
    artifact_dir = payload.get("artifactDirectoryPath")
    cwd = payload.get("cwd")

    try:
        tpath = resolve_transcript_path(
            conversation_id=conv_id,
            transcript_path=transcript_path,
            brain_root=brain_root,
        )
        brief = parse_transcript_brief(
            tpath,
            max_actions=max_actions,
            include_git_diff=include_git_diff,
            cwd=cwd,
        )
        if brief.is_subagent:
            md = render_markdown(brief)
            # 1) Write inside the subagent's own scratch folder
            if artifact_dir:
                out_dir = Path(artifact_dir) / "scratch"
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "subagent_brief.md").write_text(md, encoding="utf-8")
            # 2) Mirror into parent conversation's scratch/subagent_briefs/ if parent exists
            if brief.parent_conversation_id:
                parent_dir = brain_root / brief.parent_conversation_id
                if parent_dir.is_dir():
                    mirror_dir = parent_dir / "scratch" / "subagent_briefs"
                    mirror_dir.mkdir(parents=True, exist_ok=True)
                    (mirror_dir / f"{brief.conversation_id[:8]}.md").write_text(md, encoding="utf-8")
    except Exception:
        # Fail open per Antigravity Stop hook contract
        pass

    sys.stdout.write("{}\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract compact subagent brief from Antigravity transcript.jsonl")
    parser.add_argument("--hook-stop", action="store_true", help="Run as Antigravity Stop hook (stdin->stdout JSON)")
    parser.add_argument("--conversation-id", "-c", help="Conversation ID (full UUID or unique prefix)")
    parser.add_argument("--transcript", "-t", help="Explicit path to transcript.jsonl")
    parser.add_argument("--brain-root", default=str(DEFAULT_BRAIN_ROOT), help="Antigravity brain root directory")
    parser.add_argument("--since-step", type=int, default=0, help="Only include steps >= since_step")
    parser.add_argument("--max-actions", type=int, default=60, help="Safety cap before head/tail+error folding (60+ only)")
    parser.add_argument("--include-git-diff", action="store_true", help="Append `git diff --stat` for --cwd")
    parser.add_argument("--cwd", default=None, help="Working directory for optional git diff stat")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--output", "-o", default=None, help="Write output to file instead of stdout")
    args = parser.parse_args(argv)

    brain_root = Path(args.brain_root).expanduser()
    if args.hook_stop:
        return _run_hook_stop(
            brain_root=brain_root,
            max_actions=args.max_actions,
            include_git_diff=args.include_git_diff,
        )

    tpath = resolve_transcript_path(
        conversation_id=args.conversation_id,
        transcript_path=args.transcript,
        brain_root=brain_root,
    )
    brief = parse_transcript_brief(
        tpath,
        since_step=args.since_step,
        max_actions=args.max_actions,
        include_git_diff=args.include_git_diff,
        cwd=args.cwd,
    )
    if args.format == "json":
        text = json.dumps(brief.to_dict(), ensure_ascii=False, indent=2) + "\n"
    else:
        text = render_markdown(brief)

    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
