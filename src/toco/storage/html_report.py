"""Self-contained offline HTML trace report renderer with collapsible folder-tree RunRecords."""
from __future__ import annotations

import base64
import html
import io
import json
from pathlib import Path
from typing import Any

from PIL import Image

from toco.storage.db import RunStore, _compute_gap_ms, _to_local_hms
from toco.storage.media import MediaStore


def _thumb_data_uri(media: MediaStore, media_id: str, max_edge: int = 320) -> str | None:
    try:
        im = media.load_image(media_id)
    except Exception:
        return None
    w, h = im.size
    longest = max(w, h)
    if longest > max_edge:
        scale = max_edge / float(longest)
        im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=80, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _status_color(status: str) -> str:
    return {
        "ok": "#16a34a",
        "running": "#2563eb",
        "not_found": "#d97706",
        "ambiguous": "#d97706",
        "need_human": "#9333ea",
        "not_implemented": "#64748b",
        "blocked": "#dc2626",
        "error": "#dc2626",
    }.get(status, "#475569")


def export_session_html_report(
    store: RunStore,
    media: MediaStore,
    output_path: Path,
    *,
    session_id: str | None = None,
    embed_thumbnails: bool = True,
) -> Path:
    """Export an offline collapsible folder-tree HTML report for a session."""
    if session_id is None:
        latest = store.get_latest_session()
        if latest is None:
            raise ValueError("No sessions available to export")
        session_id = latest["session_id"]

    runs = store.list_session_runs(session_id)
    if not runs:
        raise ValueError(f"Session {session_id!r} has no RunRecords")

    totals = store.get_session_totals(session_id)
    by_parent: dict[str | None, list[dict[str, Any]]] = {}
    for r in runs:
        by_parent.setdefault(r["parent_id"], []).append(r)

    def render_node(node: dict[str, Any], depth: int = 0, prev_end: str | None = None) -> str:
        children = by_parent.get(node["run_id"], [])
        color = _status_color(node["status"])
        badge = (
            f'<span class="badge" style="background:{color}">'
            f'{html.escape(node["status"])}</span>'
        )
        s_loc = _to_local_hms(node.get("started_at")) or ""
        e_loc = _to_local_hms(node.get("ended_at")) or ""
        gap_ms = _compute_gap_ms(prev_end, node.get("started_at"))
        time_span = f"{s_loc} → {e_loc}" if (s_loc and e_loc) else s_loc
        gap_txt = f" · gap={gap_ms:.0f} ms" if (gap_ms is not None and gap_ms > 0) else ""
        timings = (node.get("output") or {}).get("timings_ms") if isinstance(node.get("output"), dict) else None
        timings_html = ""
        if isinstance(timings, dict) and timings:
            pills = " ".join(
                f'<span class="pill">{html.escape(str(k))}: {v}ms</span>'
                for k, v in timings.items()
                if isinstance(v, (int, float))
            )
            if pills:
                timings_html = f'<div class="timings">{pills}</div>'
        title = (
            f'{badge} '
            f'<span class="kind">[{html.escape(node["kind"])}]</span> '
            f'<strong>{html.escape(node["name"])}</strong> '
            f'<span class="meta">({html.escape(time_span)}{gap_txt} · {node["duration_ms"]:.1f} ms · id={html.escape(node["run_id"])}'
            f'{f" · {len(children)} children" if children else ""})</span>'
            f'<div class="summary">{html.escape(node["summary"])}</div>'
            f'{timings_html}'
        )

        thumbs_html = ""
        if embed_thumbnails and node["artifacts"]:
            imgs: list[str] = []
            for k, v in node["artifacts"].items():
                if isinstance(v, str) and (k.endswith("_id") or "image" in k or "screenshot" in k or "grid" in k or "strip" in k):
                    uri = _thumb_data_uri(media, v)
                    if uri:
                        imgs.append(
                            f'<figure><img src="{uri}" alt="{html.escape(k)}" />'
                            f'<figcaption>{html.escape(k)}: {html.escape(v)}</figcaption></figure>'
                        )
            if imgs:
                thumbs_html = '<div class="thumbs">' + "".join(imgs) + "</div>"

        payload_html = (
            '<details class="payload"><summary>JSON Payload (input / output / artifacts)</summary>'
            f'<pre>{html.escape(json.dumps({"input": node["input"], "output": node["output"], "artifacts": node["artifacts"]}, ensure_ascii=False, indent=2))}</pre>'
            "</details>"
        )
        child_parts: list[str] = []
        child_prev_end: str | None = None
        for ch in children:
            child_parts.append(render_node(ch, depth + 1, prev_end=child_prev_end))
            child_prev_end = ch.get("ended_at") or ch.get("started_at")
        children_html = "".join(child_parts)
        open_attr = " open" if depth <= 1 else ""
        return (
            f'<details class="node depth-{min(depth, 4)}"{open_attr}>'
            f"<summary>{title}</summary>"
            f'<div class="body">{thumbs_html}{payload_html}{children_html}</div>'
            "</details>"
        )

    roots = by_parent.get(None, [])
    tree_html = "".join(render_node(r, 0) for r in roots)

    doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Toco Trace Report · {html.escape(session_id)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0f172a; color:#e2e8f0; margin:0; padding:24px; }}
  h1 {{ margin:0 0 8px 0; font-size:20px; }}
  .stats {{ display:flex; gap:16px; flex-wrap:wrap; margin-bottom:20px; background:#1e293b; padding:12px 16px; border-radius:10px; font-size:13px; }}
  .stats span strong {{ color:#38bdf8; }}
  details.node {{ border:1px solid #334155; border-radius:8px; margin:8px 0; background:#111827; }}
  details.node > summary {{ cursor:pointer; padding:10px 12px; list-style:none; }}
  details.node > summary:hover {{ background:#1e293b; border-radius:8px; }}
  .body {{ padding:8px 14px 12px 18px; border-top:1px solid #1e293b; }}
  .badge {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; color:#fff; vertical-align:middle; }}
  .kind {{ color:#94a3b8; font-size:12px; }}
  .meta {{ color:#64748b; font-size:12px; }}
  .summary {{ color:#cbd5e1; font-size:13px; margin-top:4px; }}
  .timings {{ display:flex; gap:6px; flex-wrap:wrap; margin-top:5px; }}
  .pill {{ background:#1e293b; border:1px solid #334155; color:#7dd3fc; font-size:11px; padding:1px 6px; border-radius:4px; font-family:ui-monospace, SFMono-Regular, monospace; }}
  .thumbs {{ display:flex; gap:12px; flex-wrap:wrap; margin:8px 0; }}
  .thumbs figure {{ margin:0; background:#0b1220; border:1px solid #334155; border-radius:6px; padding:6px; }}
  .thumbs img {{ max-height:240px; display:block; border-radius:4px; }}
  .thumbs figcaption {{ font-size:11px; color:#94a3b8; margin-top:4px; }}
  details.payload {{ margin:6px 0; font-size:12px; }}
  details.payload pre {{ background:#020617; padding:10px; border-radius:6px; overflow:auto; max-height:320px; color:#cbd5e1; }}
</style>
</head>
<body>
  <h1>Toco Session Trace · {html.escape(session_id)}</h1>
  <div class="stats">
    <span>Tool Calls: <strong>{totals["tool_calls"]}</strong></span>
    <span>Model Calls: <strong>{totals["model_calls"]}</strong></span>
    <span>Input Tokens: <strong>{totals["input_tokens"]}</strong></span>
    <span>Cost USD: <strong>${totals["cost_usd"]:.6f}</strong></span>
    <span>Model Latency: <strong>{totals["model_latency_ms"]:.1f} ms</strong></span>
  </div>
  {tree_html}
</body>
</html>
"""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(doc, encoding="utf-8")
    return output_path
