"""3-Tier Folder-Based Roadbook, Glass-Box Macro Registry & Hybrid Search Engine (v5.3).

Storage Layout (Single Source of Truth):
  - `knowledge_base/device_macros.py`: device-level transparent Python macros (`macros.open_app`, etc.).
  - `knowledge_base/apps/<slug>/`:
      * `index.md`: cognitive overview + highest-priority user personal tips + abstract page map + pitfalls.
      * `pages/<page_id>.md`: YAML frontmatter (`id/title/parent/path/summary/aliases`) + compilable specs.
      * `macros.py`: ONLY copy of App-level Python macros (`ALIAS = "..."`), silently loaded globally at
        `run_script` start and dynamically AST-sliced/inlined by `query_roadbook` with zero drift.
      * `atlas/`: optional 9-grid visual atlas images (returned only when `include_atlas=True`).
  - `data/episode_traces/<pkg>.jsonl`: $0 L0 cold trace ring-buffer -> L1 warm memory -> >=3 promotion hint.
"""
from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
from typing import Any

from toco.models.gateway import DecisionClient
from toco.tools.extract_items import decision_filter
from toco.tools.recorder import RunRecorder

IGNORED_LAUNCHER_PACKAGES: frozenset[str] = frozenset(
    {
        "",
        "android",
        "com.android.systemui",
        "com.google.android.permissioncontroller",
        "com.android.permissioncontroller",
        "com.android.launcher",
        "com.android.launcher3",
        "com.google.android.apps.nexuslauncher",
        "com.miui.home",
        "com.huawei.android.launcher",
        "com.oppo.launcher",
        "com.sec.android.app.launcher",
    }
)

USER_TIPS_HEADING_PREFIX = "## 用户个人经验"
SHORT_MACRO_MAX_LINES = 30
SHORT_MACRO_MAX_FUNCS = 3
SEMANTIC_FULL_SCAN_LIMIT = 60
IMAGE_SUFFIXES: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp"})


# ---------------------------------------------------------------------------
# Zero-Dependency Tokenization & Weighted Field BM25
# ---------------------------------------------------------------------------


def _tokenize_cjk(text: str) -> list[str]:
    """Zero-dependency tokenizer supporting English/digit words and CJK unigrams + overlapping 2-grams."""
    s = str(text or "").lower()
    tokens: list[str] = []
    tokens.extend(re.findall(r"[a-z0-9_]+", s))
    for chunk in re.findall(r"[\u4e00-\u9fff]+", s):
        if len(chunk) == 1:
            tokens.append(chunk)
        else:
            for i in range(len(chunk)):
                tokens.append(chunk[i])
                if i + 1 < len(chunk):
                    tokens.append(chunk[i : i + 2])
    return tokens


def _bm25_rank(query: str, docs: list[str], *, k1: float = 1.5, b: float = 0.75) -> list[tuple[int, float]]:
    """Lightweight pure-Python BM25 scorer returning `[(doc_idx, score), ...]` sorted descending."""
    if not docs:
        return []
    return _weighted_bm25_rank(query, [{"high": "", "mid": "", "low": d} for d in docs], k1=k1, b=b)


def _weighted_bm25_rank(
    query: str,
    docs: list[dict[str, str]],
    *,
    weights: tuple[float, float, float] = (3.0, 2.0, 1.0),
    k1: float = 1.5,
    b: float = 0.75,
) -> list[tuple[int, float]]:
    """Field-weighted pure-Python BM25: `high(3x) > mid(2x) > low(1x)`."""
    if not docs:
        return []
    q_toks = _tokenize_cjk(query)
    if not q_toks:
        return [(i, 0.0) for i in range(len(docs))]

    wh, wm, wl = weights
    doc_tf_maps: list[dict[str, float]] = []
    doc_lens: list[float] = []
    df: dict[str, int] = {}

    for d in docs:
        t_high = _tokenize_cjk(d.get("high", ""))
        t_mid = _tokenize_cjk(d.get("mid", ""))
        t_low = _tokenize_cjk(d.get("low", ""))
        tf_map: dict[str, float] = {}
        for tok in t_high:
            tf_map[tok] = tf_map.get(tok, 0.0) + wh
        for tok in t_mid:
            tf_map[tok] = tf_map.get(tok, 0.0) + wm
        for tok in t_low:
            tf_map[tok] = tf_map.get(tok, 0.0) + wl
        for tok in tf_map:
            df[tok] = df.get(tok, 0) + 1
        doc_tf_maps.append(tf_map)
        doc_lens.append(max(1.0, len(t_high) * wh + len(t_mid) * wm + len(t_low) * wl))

    n_docs = len(docs)
    avgdl = sum(doc_lens) / max(1, n_docs)

    scores: list[tuple[int, float]] = []
    for idx, tf_map in enumerate(doc_tf_maps):
        dl = doc_lens[idx]
        sc = 0.0
        for qw in q_toks:
            tf = tf_map.get(qw, 0.0)
            if tf <= 0.0:
                continue
            idf = math.log(1.0 + (n_docs - df.get(qw, 0) + 0.5) / (df.get(qw, 0) + 0.5))
            denom = tf + k1 * (1.0 - b + b * (dl / max(1.0, avgdl)))
            sc += idf * ((tf * (k1 + 1.0)) / max(1e-9, denom))
        scores.append((idx, round(sc, 4)))

    scores.sort(key=lambda pair: (-pair[1], pair[0]))
    return scores


def _safe_slug(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._\-\u4e00-\u9fff]+", "_", str(name or "").strip()).strip("_")
    return cleaned or "unknown"


def _safe_py_ident(name: str) -> str | None:
    s = str(name or "").strip()
    if s and s.isidentifier() and not s.startswith("_"):
        return s
    return None


def _safe_ascii_py_ident(name: str) -> str | None:
    s = _safe_py_ident(name)
    if s and s.isascii():
        return s
    return None


# ---------------------------------------------------------------------------
# Zero-Dependency YAML Frontmatter Parser / Serializer
# ---------------------------------------------------------------------------


def _unquote_yaml_scalar(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1]
    return s


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse lightweight YAML frontmatter (`--- ... ---`) without external YAML libraries."""
    raw = str(text or "")
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, raw

    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}, raw

    meta: dict[str, Any] = {}
    cur_list_key: str | None = None
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and cur_list_key is not None:
            val = _unquote_yaml_scalar(stripped[2:])
            if val:
                meta.setdefault(cur_list_key, []).append(val)
            continue
        if ":" in line:
            key_raw, val_raw = line.split(":", 1)
            key = key_raw.strip()
            val = val_raw.strip()
            cur_list_key = None
            if not key:
                continue
            if not val:
                meta[key] = []
                cur_list_key = key
            elif val.startswith("[") and val.endswith("]"):
                inner = val[1:-1].strip()
                if not inner:
                    meta[key] = []
                else:
                    meta[key] = [
                        _unquote_yaml_scalar(part)
                        for part in re.split(r"[,，]", inner)
                        if _unquote_yaml_scalar(part)
                    ]
            else:
                meta[key] = _unquote_yaml_scalar(val)

    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return meta, body


def render_frontmatter(meta: dict[str, Any], body: str) -> str:
    """Serialize clean lightweight YAML frontmatter + Markdown body."""
    ordered_lines = ["---"]
    for k, v in meta.items():
        if v is None:
            continue
        if isinstance(v, list):
            clean = [str(x).strip() for x in v if str(x).strip()]
            if not clean and k == "parent":
                continue
            ordered_lines.append(f"{k}: [{', '.join(clean)}]")
        else:
            sv = str(v).strip()
            if sv:
                ordered_lines.append(f"{k}: {sv}")
    ordered_lines.append("---")
    ordered_lines.append("")
    return "\n".join(ordered_lines) + body.strip() + "\n"


def _extract_headings(md: str) -> str:
    return " ".join(
        ln.lstrip("#").strip()
        for ln in str(md or "").splitlines()
        if ln.lstrip().startswith("#")
    )


def _extract_user_tips(index_body: str) -> list[str]:
    """Extract bullet tips under `## 用户个人经验...` section in `index.md`."""
    lines = str(index_body or "").splitlines()
    in_sec = False
    tips: list[str] = []
    for ln in lines:
        s = ln.strip()
        if s.startswith("## "):
            if s.startswith(USER_TIPS_HEADING_PREFIX):
                in_sec = True
                continue
            if in_sec:
                break
        if in_sec and (s.startswith("- ") or s.startswith("* ")):
            item = s[2:].strip()
            if item and not (item.startswith("（") and item.endswith("）")) and not (item.startswith("(") and item.endswith(")")):
                tips.append(item)
    return tips


def _upsert_user_tip_in_body(index_body: str, tip: str) -> tuple[str, bool]:
    """Safely insert a single user tip into `## 用户个人经验（最高优先级）`, idempotent & non-destructive."""
    clean_tip = re.sub(r"\s+", " ", str(tip or "").strip())
    if not clean_tip:
        return index_body, False

    existing = _extract_user_tips(index_body)
    norm_new = re.sub(r"\s+", "", clean_tip).lower()
    if any(re.sub(r"\s+", "", t).lower() == norm_new for t in existing):
        return index_body, False

    lines = str(index_body or "").splitlines()
    sec_start = None
    sec_end = len(lines)
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("## "):
            if sec_start is None and s.startswith(USER_TIPS_HEADING_PREFIX):
                sec_start = i
            elif sec_start is not None:
                sec_end = i
                break

    if sec_start is None:
        # Insert section cleanly right after the first `# title` (or at top)
        insert_at = 0
        for i, ln in enumerate(lines):
            if ln.strip().startswith("# "):
                insert_at = i + 1
                break
        block = ["", f"{USER_TIPS_HEADING_PREFIX}（最高优先级）", f"- {clean_tip}", ""]
        new_lines = lines[:insert_at] + block + lines[insert_at:]
        return "\n".join(new_lines).strip() + "\n", True

    # Remove placeholder bullet if present inside section
    cleaned_sec: list[str] = [lines[sec_start]]
    for ln in lines[sec_start + 1 : sec_end]:
        s = ln.strip()
        if s.startswith(("- （", "* （", "- (", "* (")) and ("暂无" in s or "由用户" in s or "优先级高于" in s):
            continue
        cleaned_sec.append(ln)

    # Strip trailing blank lines inside section before appending tip
    while len(cleaned_sec) > 1 and not cleaned_sec[-1].strip():
        cleaned_sec.pop()
    cleaned_sec.append(f"- {clean_tip}")
    cleaned_sec.append("")

    new_lines = lines[:sec_start] + cleaned_sec + lines[sec_end:]
    return "\n".join(new_lines).strip() + "\n", True


# ---------------------------------------------------------------------------
# Single-Source-of-Truth AST Macro Inspector
# ---------------------------------------------------------------------------


def _format_fn_signature(node: ast.FunctionDef) -> str:
    try:
        args_str = ast.unparse(node.args)
    except Exception:
        args_str = ", ".join(a.arg for a in node.args.args)
    return f"def {node.name}({args_str}):"


def _collect_referenced_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            names.add(sub.id)
    return names


def inspect_macros_source(source: str, *, namespace_prefix: str = "macros") -> dict[str, Any]:
    """Inspect a `macros.py` file via AST without executing it.

    Returns aliases, effective line count, `is_short` auto-inline flag, and structured function metadata
    including exact source slices (plus referenced private `_helper` defs).
    """
    raw = str(source or "")
    lines = raw.splitlines()
    eff_lines = sum(1 for ln in lines if ln.strip() and not ln.strip().startswith("#"))
    try:
        tree = ast.parse(raw)
    except SyntaxError as exc:
        return {
            "ok": False,
            "error": f"SyntaxError line {exc.lineno}: {exc.msg}",
            "aliases": [],
            "effective_lines": eff_lines,
            "is_short": False,
            "functions": [],
            "raw_source": raw,
        }

    aliases: list[str] = []
    public_nodes: list[ast.FunctionDef] = []
    private_nodes: dict[str, ast.FunctionDef] = {}

    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and tgt.id in ("ALIAS", "ALIASES"):
                    try:
                        val = ast.literal_eval(stmt.value)
                    except Exception:
                        continue
                    if isinstance(val, str):
                        ident = _safe_ascii_py_ident(val)
                        if ident and ident not in aliases:
                            aliases.append(ident)
                    elif isinstance(val, (list, tuple)):
                        for item in val:
                            ident = _safe_ascii_py_ident(str(item))
                            if ident and ident not in aliases:
                                aliases.append(ident)
        elif isinstance(stmt, ast.FunctionDef):
            if stmt.name.startswith("_"):
                private_nodes[stmt.name] = stmt
            else:
                public_nodes.append(stmt)

    def _slice_node(fn_node: ast.FunctionDef) -> str:
        start = fn_node.lineno
        if fn_node.decorator_list:
            start = min(start, *(d.lineno for d in fn_node.decorator_list))
        end = fn_node.end_lineno or fn_node.lineno
        return "\n".join(lines[start - 1 : end])

    functions: list[dict[str, Any]] = []
    for fn in public_nodes:
        doc = (ast.get_docstring(fn) or "").strip()
        first_line = next((ln.strip() for ln in doc.splitlines() if ln.strip()), "")
        # Chase transitive private `_helper` references via BFS
        needed_priv: set[str] = set()
        queue = list(_collect_referenced_names(fn))
        while queue:
            nm = queue.pop()
            if nm in private_nodes and nm not in needed_priv:
                needed_priv.add(nm)
                queue.extend(_collect_referenced_names(private_nodes[nm]))
        helper_blocks = [
            _slice_node(pnode)
            for pname, pnode in private_nodes.items()
            if pname in needed_priv
        ]
        fn_src = _slice_node(fn)
        sliced_full = ("\n\n".join([*helper_blocks, fn_src])) if helper_blocks else fn_src
        sig = _format_fn_signature(fn)
        call_path = f"{namespace_prefix}.{fn.name}" if namespace_prefix else fn.name
        functions.append(
            {
                "name": fn.name,
                "call": call_path,
                "signature": sig,
                "doc": doc,
                "doc_first_line": first_line,
                "source": sliced_full,
            }
        )

    is_short = (eff_lines <= SHORT_MACRO_MAX_LINES) and (len(functions) <= SHORT_MACRO_MAX_FUNCS)
    return {
        "ok": True,
        "error": None,
        "aliases": aliases,
        "effective_lines": eff_lines,
        "is_short": is_short,
        "functions": functions,
        "raw_source": raw.strip(),
    }


def _validate_macro_code_safety(code: str) -> tuple[bool, str | None]:
    """Validate macro Python source against sandbox AST security rules (lazy import avoids circularity)."""
    from toco.tools.script_sandbox import SCRIPT_PROFILES, validate_script_ast

    ok, err, _ = validate_script_ast(code, SCRIPT_PROFILES["full"])
    return ok, err


# ---------------------------------------------------------------------------
# RoadbookV2Manager (Upgraded to v5.3 Folder + Hybrid Search + Global Macros)
# ---------------------------------------------------------------------------


class RoadbookV2Manager:
    """Manages directory-based App roadbooks, glass-box macros, hybrid search, and L0/L1 warm traces."""

    def __init__(
        self,
        *,
        kb_dir: Path,
        traces_dir: Path,
        decision_client: DecisionClient | None = None,
        decision_model: str = "gemini-decision-2",
        recorder: RunRecorder | None = None,
        max_traces_per_app: int = 20,
        promotion_threshold: int = 3,
    ):
        self.kb_dir = Path(kb_dir)
        self.apps_dir = self.kb_dir / "apps"
        self.device_macros_path = self.kb_dir / "device_macros.py"
        self.traces_dir = Path(traces_dir)
        self.decision_client = decision_client
        self.decision_model = decision_model
        self.recorder = recorder
        self.max_traces_per_app = max(5, int(max_traces_per_app))
        self.promotion_threshold = max(2, int(promotion_threshold))

        self.apps_dir.mkdir(parents=True, exist_ok=True)
        self.traces_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # L0 Cold Trace Auto-Recording ($0)
    # ------------------------------------------------------------------

    def record_episode_trace(
        self,
        *,
        package: str | None,
        app_name: str,
        goal: str,
        path_steps: list[str],
        notes: list[str] | None = None,
        pitfalls: list[str] | None = None,
        ok: bool = True,
    ) -> dict[str, Any]:
        """Silently persist a compact L0 trace JSONL entry ($0 cost, ring-buffered to 20 entries)."""
        pkg = (package or "").strip()
        if not ok or len(path_steps) < 2:
            return {"recorded": False, "reason": "trivial_or_failed"}
        if pkg.lower() in IGNORED_LAUNCHER_PACKAGES:
            return {"recorded": False, "reason": "launcher_ignored"}

        file_key = _safe_slug(pkg or app_name)
        trace_file = self.traces_dir / f"{file_key}.jsonl"
        entry = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "app": app_name.strip() or pkg,
            "package": pkg,
            "goal": goal.strip()[:140],
            "path": [str(s)[:60] for s in path_steps[:12]],
            "notes": [str(n)[:120] for n in (notes or [])[:4]],
            "pitfalls": [str(p)[:100] for p in (pitfalls or [])[:4]],
        }

        existing: list[dict[str, Any]] = []
        if trace_file.is_file():
            for raw in trace_file.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line:
                    continue
                try:
                    existing.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        existing.append(entry)
        if len(existing) > self.max_traces_per_app:
            existing = existing[-self.max_traces_per_app :]

        trace_file.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in existing) + "\n",
            encoding="utf-8",
        )
        return {
            "recorded": True,
            "trace_file": str(trace_file),
            "trace_count": len(existing),
            "promotion_ready": len(existing) >= self.promotion_threshold,
        }

    # ------------------------------------------------------------------
    # Folder-Based App Roadbook Loader & Helpers
    # ------------------------------------------------------------------

    def _load_app_folder(self, app_dir: Path) -> dict[str, Any] | None:
        if not app_dir.is_dir():
            return None
        slug = app_dir.name
        index_path = app_dir / "index.md"
        meta: dict[str, Any] = {}
        index_body = ""
        if index_path.is_file():
            meta, index_body = parse_frontmatter(index_path.read_text(encoding="utf-8"))

        app_name = str(meta.get("app_name") or slug).strip()
        packages = [str(p).strip() for p in (meta.get("packages") or []) if str(p).strip()]
        raw_aliases: list[str] = []
        if meta.get("alias"):
            raw_aliases.append(str(meta["alias"]).strip())
        if isinstance(meta.get("aliases"), list):
            raw_aliases.extend(str(a).strip() for a in meta["aliases"] if str(a).strip())

        # Inspect macros.py (single source of truth)
        macros_path = app_dir / "macros.py"
        macros_info: dict[str, Any] = {
            "ok": True,
            "aliases": [],
            "effective_lines": 0,
            "is_short": True,
            "functions": [],
            "raw_source": "",
        }
        primary_ns = (
            next((ident for a in raw_aliases if (ident := _safe_ascii_py_ident(a))), None)
            or _safe_ascii_py_ident(slug)
            or next((ident for a in raw_aliases if (ident := _safe_py_ident(a))), None)
            or _safe_py_ident(slug)
            or slug
        )
        if macros_path.is_file():
            src = macros_path.read_text(encoding="utf-8")
            prelim = inspect_macros_source(src, namespace_prefix="")
            for a in prelim.get("aliases") or []:
                if a not in raw_aliases:
                    raw_aliases.append(a)
            prelim_ascii = next((ident for a in (prelim.get("aliases") or []) if (ident := _safe_ascii_py_ident(a))), None)
            if prelim_ascii:
                primary_ns = prelim_ascii
            macros_info = inspect_macros_source(src, namespace_prefix=f"macros.{primary_ns}")

        dedup_aliases: list[str] = []
        for a in raw_aliases:
            if a and a not in dedup_aliases:
                dedup_aliases.append(a)

        # Load pages/*.md
        pages_dir = app_dir / "pages"
        pages: dict[str, dict[str, Any]] = {}
        if pages_dir.is_dir():
            for pfile in sorted(pages_dir.glob("*.md")):
                pmeta, pbody = parse_frontmatter(pfile.read_text(encoding="utf-8"))
                pid = str(pmeta.get("id") or pfile.stem).strip()
                title = str(pmeta.get("title") or "").strip()
                if not title:
                    for ln in pbody.splitlines():
                        if ln.strip().startswith("# "):
                            title = ln.strip()[2:].strip()
                            break
                    title = title or pid
                palias = pmeta.get("aliases") or []
                if isinstance(palias, str):
                    palias = [palias]
                raw_parent = pmeta.get("parent")
                if not raw_parent and pmeta.get("parent_chain"):
                    pc = pmeta.get("parent_chain")
                    if isinstance(pc, list) and pc:
                        cleaned_pc = [str(x).strip() for x in pc if str(x).strip()]
                        if cleaned_pc and cleaned_pc[-1] == pid:
                            raw_parent = cleaned_pc[-2] if len(cleaned_pc) >= 2 else ""
                        else:
                            raw_parent = cleaned_pc[-1] if cleaned_pc else ""
                    else:
                        raw_parent = pc
                if isinstance(raw_parent, list):
                    cleaned_p = [str(x).strip() for x in raw_parent if str(x).strip()]
                    if cleaned_p and cleaned_p[-1] == pid:
                        parent_str = cleaned_p[-2] if len(cleaned_p) >= 2 else ""
                    else:
                        parent_str = cleaned_p[-1] if cleaned_p else ""
                else:
                    parent_str = str(raw_parent or "").strip()
                    if parent_str == "[]" or parent_str == pid:
                        parent_str = ""
                raw_path_meta = pmeta.get("path") or pmeta.get("breadcrumb") or ""
                if isinstance(raw_path_meta, list):
                    raw_path_meta = " > ".join(str(x).strip() for x in raw_path_meta if str(x).strip())
                pages[pid] = {
                    "id": pid,
                    "title": title,
                    "parent": parent_str,
                    "path": str(raw_path_meta).strip(),
                    "summary": str(pmeta.get("summary") or "").strip(),
                    "aliases": [str(a).strip() for a in palias if str(a).strip()],
                    "content": pbody.strip(),
                    "file": str(pfile),
                }

        # Auto-resolve breadcrumb & parent_chain for every page
        for pid, pg in pages.items():
            chain_ids: list[str] = []
            chain_titles: list[str] = []
            cur = pid
            seen: set[str] = set()
            while cur and cur not in seen:
                seen.add(cur)
                chain_ids.append(cur)
                node = pages.get(cur)
                if node is None:
                    chain_titles.append(cur)
                    break
                chain_titles.append(node["title"])
                cur = node.get("parent") or ""
            chain_ids.reverse()
            chain_titles.reverse()
            pg["parent_chain"] = chain_ids
            pg["breadcrumb"] = pg["path"] or (" > ".join(chain_titles))

        # Load optional atlas image paths
        atlas_dir = app_dir / "atlas"
        atlas_files: list[str] = []
        if atlas_dir.is_dir():
            for img_p in sorted(atlas_dir.iterdir()):
                if img_p.is_file() and img_p.suffix.lower() in IMAGE_SUFFIXES:
                    atlas_files.append(str(img_p))

        return {
            "slug": slug,
            "app_name": app_name,
            "aliases": dedup_aliases,
            "primary_macro_ns": primary_ns,
            "packages": packages,
            "updated_at": str(meta.get("updated_at") or ""),
            "index_md": index_body.strip(),
            "user_tips": _extract_user_tips(index_body),
            "pages": pages,
            "macros_info": macros_info,
            "atlas_files": atlas_files,
            "dir": str(app_dir),
        }

    def _iter_app_folders(self) -> list[dict[str, Any]]:
        if not self.apps_dir.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for d in sorted(self.apps_dir.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                loaded = self._load_app_folder(d)
                if loaded is not None:
                    out.append(loaded)
        return out

    def _find_app_folder(self, app: str) -> dict[str, Any] | None:
        q = str(app or "").strip().lower()
        if not q:
            return None
        apps = self._iter_app_folders()
        # 1. Exact match on slug / app_name / alias / package
        for entry in apps:
            cands = [
                entry["slug"].lower(),
                entry["app_name"].lower(),
                *[a.lower() for a in entry["aliases"]],
                *[p.lower() for p in entry["packages"]],
            ]
            if any(q == c for c in cands if c):
                return entry
        # 2. Substring match
        for entry in apps:
            cands = [
                entry["slug"].lower(),
                entry["app_name"].lower(),
                *[a.lower() for a in entry["aliases"]],
                *[p.lower() for p in entry["packages"]],
            ]
            if any((len(q) >= 2 and q in c) or (len(c) >= 2 and c in q) for c in cands if c):
                return entry
        return None

    # ------------------------------------------------------------------
    # Silent Global Macro Loader for `ScriptOrchestrator`
    # ------------------------------------------------------------------

    def load_all_macros(self) -> dict[str, Any]:
        """Collect all device & App macros from disk for silent global loading into `run_script`.

        Every macro file is AST-validated before inclusion; a broken macro file is safely skipped
        without affecting other macros.
        """
        device_sources: list[str] = []
        if self.device_macros_path.is_file():
            src = self.device_macros_path.read_text(encoding="utf-8")
            ok, _ = _validate_macro_code_safety(src)
            if ok:
                device_sources.append(src)

        app_namespaces: dict[str, dict[str, Any]] = {}
        for entry in self._iter_app_folders():
            mpath = Path(entry["dir"]) / "macros.py"
            if not mpath.is_file():
                continue
            src = mpath.read_text(encoding="utf-8")
            ok, _ = _validate_macro_code_safety(src)
            if not ok:
                continue
            valid_aliases = [
                ident
                for a in entry["aliases"]
                if (ident := _safe_ascii_py_ident(a)) is not None and ident != entry["slug"]
            ]
            app_namespaces[entry["slug"]] = {
                "source": src,
                "aliases": valid_aliases,
                "file": str(mpath),
            }

        return {
            "device_sources": device_sources,
            "app_namespaces": app_namespaces,
        }

    # ------------------------------------------------------------------
    # Write APIs: `add_user_tip`, `save_app_roadbook`
    # ------------------------------------------------------------------

    def add_user_tip(
        self,
        app: str,
        tip: str,
        *,
        app_name: str | None = None,
        slug: str | None = None,
        alias: str | None = None,
        packages: list[str] | None = None,
    ) -> dict[str, Any]:
        """Safely append a personal user tip to `apps/<slug>/index.md` under highest-priority section."""
        clean_tip = re.sub(r"\s+", " ", str(tip or "").strip())
        if not clean_tip:
            return {"ok": False, "error": "tip 不能为空。"}

        existing = self._find_app_folder(slug or app)
        if existing is not None:
            app_dir = Path(existing["dir"])
            eff_slug = existing["slug"]
            index_path = app_dir / "index.md"
            meta, body = parse_frontmatter(index_path.read_text(encoding="utf-8")) if index_path.is_file() else ({}, "")
            meta.setdefault("slug", eff_slug)
            meta.setdefault("app_name", app_name or existing["app_name"])
            if alias and not meta.get("alias"):
                meta["alias"] = alias
            if packages:
                cur_pkgs = list(meta.get("packages") or [])
                for pk in packages:
                    if pk and pk not in cur_pkgs:
                        cur_pkgs.append(pk)
                meta["packages"] = cur_pkgs
            meta["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        else:
            eff_slug = _safe_slug(slug or app)
            eff_name = (app_name or app or eff_slug).strip()
            app_dir = self.apps_dir / eff_slug
            app_dir.mkdir(parents=True, exist_ok=True)
            (app_dir / "pages").mkdir(exist_ok=True)
            index_path = app_dir / "index.md"
            meta = {
                "slug": eff_slug,
                "app_name": eff_name,
                "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            }
            if alias:
                meta["alias"] = alias.strip()
            if packages:
                meta["packages"] = [p.strip() for p in packages if p.strip()]
            body = (
                f"# {eff_name}操作导航\n\n"
                f"{USER_TIPS_HEADING_PREFIX}（最高优先级）\n"
                "- （暂无）\n\n"
                "## App 设计逻辑与交互心智\n"
                "- （待补充）\n\n"
                "## 页面导航地图（抽象概览，按需读 `pages/*.md`）\n"
                "- （待补充）\n\n"
                "## 全局高频坑点\n"
                "- （待补充）\n"
            )

        new_body, added = _upsert_user_tip_in_body(body, clean_tip)
        index_path.write_text(render_frontmatter(meta, new_body), encoding="utf-8")
        all_tips = _extract_user_tips(new_body)
        return {
            "ok": True,
            "slug": eff_slug,
            "app_name": meta.get("app_name", eff_slug),
            "added": added,
            "tip": clean_tip,
            "total_tips": len(all_tips),
            "path": str(index_path),
        }

    def save_app_roadbook(
        self,
        *,
        slug: str,
        app_name: str | None = None,
        alias: str | None = None,
        aliases: list[str] | None = None,
        packages: list[str] | None = None,
        index_body: str | None = None,
        pages: dict[str, str | dict[str, Any]] | None = None,
        macros_code: str | None = None,
        append_macros_code: str | None = None,
        preserve_user_tips: bool = True,
    ) -> dict[str, Any]:
        """Create or incrementally update a folder-based App roadbook (or `_device` macros) with AST checks."""
        raw_slug = str(slug or "").strip()
        if raw_slug in ("_device", "device", "device_macros"):
            code = macros_code or append_macros_code or ""
            if not code.strip():
                return {"ok": False, "error": "更新设备宏时必须提供 `macros_code` 或 `append_macros_code`。"}
            if append_macros_code and not macros_code and self.device_macros_path.is_file():
                combined = self.device_macros_path.read_text(encoding="utf-8").rstrip() + "\n\n" + append_macros_code.strip() + "\n"
            else:
                combined = code.strip() + "\n"
            ok_ast, err_ast = _validate_macro_code_safety(combined)
            if not ok_ast:
                return {"ok": False, "error": f"设备宏 AST 安全/语法校验未通过：{err_ast}"}
            self.device_macros_path.write_text(combined, encoding="utf-8")
            info = inspect_macros_source(combined, namespace_prefix="macros")
            return {
                "ok": True,
                "slug": "_device",
                "path": str(self.device_macros_path),
                "n_macros": len(info["functions"]),
                "macros": [f["name"] for f in info["functions"]],
            }

        safe = _safe_slug(raw_slug or (app_name or ""))
        app_dir = self.apps_dir / safe
        pages_dir = app_dir / "pages"

        # Pre-validate macros BEFORE writing anything to disk
        final_macro_code: str | None = None
        if macros_code is not None:
            final_macro_code = macros_code.strip() + "\n"
        elif append_macros_code is not None:
            mpath = app_dir / "macros.py"
            prev = mpath.read_text(encoding="utf-8").rstrip() if mpath.is_file() else ""
            final_macro_code = (prev + "\n\n" + append_macros_code.strip() + "\n") if prev else (append_macros_code.strip() + "\n")

        if final_macro_code is not None and final_macro_code.strip():
            ok_ast, err_ast = _validate_macro_code_safety(final_macro_code)
            if not ok_ast:
                return {"ok": False, "error": f"App 宏 `macros.py` AST 安全/语法校验未通过：{err_ast}"}

        app_dir.mkdir(parents=True, exist_ok=True)
        pages_dir.mkdir(exist_ok=True)

        # Update or initialize index.md
        index_path = app_dir / "index.md"
        old_meta, old_body = (
            parse_frontmatter(index_path.read_text(encoding="utf-8"))
            if index_path.is_file()
            else ({}, "")
        )
        old_tips = _extract_user_tips(old_body)

        meta = dict(old_meta)
        meta["slug"] = safe
        if app_name:
            meta["app_name"] = app_name.strip()
        else:
            meta.setdefault("app_name", safe)
        if alias:
            meta["alias"] = alias.strip()
        if aliases is not None:
            meta["aliases"] = [str(a).strip() for a in aliases if str(a).strip()]
        if packages is not None:
            meta["packages"] = [str(p).strip() for p in packages if str(p).strip()]
        meta["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        warnings: list[str] = []
        deprecated_re = re.compile(
            r'method\s*=\s*["\'](?:gboard_chip|clipboard_ctrl_v)["\']'
            r'|clear(?:_first)?\s*=\s*(?:True|False)'
            r'|press_enter\s*=\s*(?:True|False)'
            r'|press_key\(\s*["\'](?:ENTER|DELETE|DEL|BACKSPACE)["\']'
            r'|\bGboard\b'
            r'|\bxy\s*=\s*[\(\[]\s*\d'
            r'|[xy]\s*[≈~]\s*\d{2,4}'
            r'|\[\s*\d{2,3}\s*,\s*\d{2,3}\s*\]'
            r'|\b(?:run_plan|read_roadbook|write_roadbook)\b',
            re.IGNORECASE,
        )

        def _extract_h1(md_text: str) -> str:
            for ln in (md_text or "").splitlines():
                s = ln.strip()
                if s.startswith("# ") and len(s) > 2:
                    return s[2:].strip()
            return ""

        def _resolve_parent_val(val_parent: Any, val_chain: Any, *, self_pid: str = "") -> str:
            cand = ""
            if val_parent is not None and str(val_parent).strip() and str(val_parent).strip() != "[]":
                if isinstance(val_parent, list):
                    cleaned = [str(x).strip() for x in val_parent if str(x).strip()]
                    if cleaned and cleaned[-1] == self_pid:
                        cand = cleaned[-2] if len(cleaned) >= 2 else ""
                    else:
                        cand = cleaned[-1] if cleaned else ""
                else:
                    cand = str(val_parent).strip()
            elif isinstance(val_chain, list) and val_chain:
                cleaned = [str(x).strip() for x in val_chain if str(x).strip()]
                if cleaned and cleaned[-1] == self_pid:
                    cand = cleaned[-2] if len(cleaned) >= 2 else ""
                else:
                    cand = cleaned[-1] if cleaned else ""
            elif isinstance(val_chain, str) and val_chain.strip():
                parts = [x.strip() for x in re.split(r"[>/→,]+", val_chain) if x.strip()]
                if parts and parts[-1] == self_pid:
                    cand = parts[-2] if len(parts) >= 2 else ""
                else:
                    cand = parts[-1] if parts else ""
            return "" if cand == self_pid else cand

        if index_body is not None:
            ib_meta, ib_clean = parse_frontmatter(index_body)
            if ib_meta:
                for k, v in ib_meta.items():
                    if k != "slug":
                        meta.setdefault(k, v)
            new_body = ib_clean
            if USER_TIPS_HEADING_PREFIX not in new_body:
                lines_nb = new_body.splitlines()
                tips_block = [f"{USER_TIPS_HEADING_PREFIX}（最高优先级）", "- （暂无）", ""]
                if lines_nb and lines_nb[0].strip().startswith("# "):
                    new_body = "\n".join([lines_nb[0], "", *tips_block, *lines_nb[1:]]).strip() + "\n"
                else:
                    new_body = "\n".join([*tips_block, new_body]).strip() + "\n"
            if preserve_user_tips and old_tips:
                for t in old_tips:
                    new_body, _ = _upsert_user_tip_in_body(new_body, t)
            if deprecated_re.search(new_body):
                warnings.append("index.md 含已废弃语法/硬编码坐标或特定输入法品牌，建议改用纯触控语义写法。")
            index_path.write_text(render_frontmatter(meta, new_body), encoding="utf-8")
        elif not index_path.is_file() or any(x is not None for x in (app_name, alias, aliases, packages)):
            body_to_write = old_body or (
                f"# {meta['app_name']}操作导航\n\n"
                f"{USER_TIPS_HEADING_PREFIX}（最高优先级）\n"
                "- （暂无）\n\n"
                "## 页面导航地图（抽象概览，按需读 `pages/*.md`）\n"
                "- （见 `pages/*.md`）\n"
            )
            index_path.write_text(render_frontmatter(meta, body_to_write), encoding="utf-8")

        # Write pages/*.md
        written_pages: list[str] = []
        written_page_meta: list[tuple[str, str, str]] = []
        if pages:
            for raw_pid, spec in pages.items():
                pid = _safe_slug(raw_pid)
                pfile = pages_dir / f"{pid}.md"
                old_pm: dict[str, Any] = {}
                if pfile.is_file():
                    try:
                        old_pm, _ = parse_frontmatter(pfile.read_text(encoding="utf-8"))
                    except Exception:
                        old_pm = {}
                if isinstance(spec, str):
                    pm, pb = parse_frontmatter(spec)
                    body_txt = pb if pm else spec
                    merged_pm = dict(old_pm)
                    merged_pm.update(pm)
                    merged_pm.setdefault("id", pid)
                    if not merged_pm.get("title") or merged_pm.get("title") == pid:
                        merged_pm["title"] = _extract_h1(body_txt) or merged_pm.get("title") or pid
                    p_str = _resolve_parent_val(merged_pm.get("parent"), merged_pm.get("parent_chain"), self_pid=pid)
                    if p_str:
                        merged_pm["parent"] = p_str
                    else:
                        merged_pm.pop("parent", None)
                    merged_pm.pop("parent_chain", None)
                    if not merged_pm.get("path"):
                        merged_pm["path"] = str(merged_pm.pop("breadcrumb", "") or "")
                    if not merged_pm.get("summary"):
                        warnings.append(f"页面 `{pid}` 缺少 `summary` 元数据，建议以结构化 dict 补齐以提升搜索精度。")
                    if deprecated_re.search(body_txt):
                        warnings.append(f"页面 `{pid}` 含已废弃语法/硬编码坐标或特定输入法品牌，建议改用纯触控语义写法。")
                    pfile.write_text(render_frontmatter(merged_pm, body_txt), encoding="utf-8")
                    written_page_meta.append((pid, str(merged_pm.get("title") or pid), str(merged_pm.get("summary") or "")))
                elif isinstance(spec, dict):
                    merged_pm = dict(old_pm)
                    pbody = str(spec.get("body") or spec.get("content") or "").strip()
                    raw_path = spec.get("path") or spec.get("breadcrumb")
                    if spec.get("id"):
                        merged_pm["id"] = str(spec["id"])
                    else:
                        merged_pm.setdefault("id", pid)
                    if spec.get("title"):
                        merged_pm["title"] = str(spec["title"])
                    else:
                        merged_pm.setdefault("title", _extract_h1(pbody) or pid)
                    p_str = _resolve_parent_val(spec.get("parent"), spec.get("parent_chain"), self_pid=pid)
                    if p_str or "parent" in spec or "parent_chain" in spec:
                        merged_pm["parent"] = p_str
                    else:
                        merged_pm.setdefault("parent", "")
                    if merged_pm.get("parent") == pid:
                        merged_pm["parent"] = ""
                    merged_pm.pop("parent_chain", None)
                    if raw_path is not None and str(raw_path).strip():
                        if isinstance(raw_path, list):
                            merged_pm["path"] = " > ".join(str(x).strip() for x in raw_path if str(x).strip())
                        else:
                            merged_pm["path"] = str(raw_path).strip()
                    else:
                        merged_pm.setdefault("path", "")
                    if "summary" in spec and spec["summary"] is not None:
                        merged_pm["summary"] = str(spec["summary"])
                    else:
                        merged_pm.setdefault("summary", "")
                    if "aliases" in spec and spec["aliases"] is not None:
                        merged_pm["aliases"] = list(spec["aliases"])
                    else:
                        merged_pm.setdefault("aliases", [])
                    if not merged_pm.get("summary"):
                        warnings.append(f"页面 `{pid}` 缺少 `summary` 元数据，建议补齐。")
                    if deprecated_re.search(pbody):
                        warnings.append(f"页面 `{pid}` 含已废弃语法/硬编码坐标或特定输入法品牌，建议改用纯触控语义写法。")
                    pfile.write_text(render_frontmatter(merged_pm, pbody), encoding="utf-8")
                    written_page_meta.append((pid, str(merged_pm.get("title") or pid), str(merged_pm.get("summary") or "")))
                written_pages.append(pid)

        # Auto-sync newly written page summaries into index.md navigation map + refresh updated_at
        if written_page_meta and index_path.is_file():
            try:
                cur_meta, cur_body = parse_frontmatter(index_path.read_text(encoding="utf-8"))
                cur_meta["updated_at"] = meta["updated_at"]
                to_add: list[str] = []
                for pid, ptitle, psummary in written_page_meta:
                    if f"`{pid}`" in cur_body:
                        continue
                    t_clean = ptitle.strip()
                    s_clean = psummary.strip()
                    if s_clean and t_clean and t_clean != pid:
                        to_add.append(f"- `{pid}`（{t_clean}）：{s_clean}")
                    elif s_clean:
                        to_add.append(f"- `{pid}`：{s_clean}")
                    else:
                        to_add.append(f"- `{pid}`：{t_clean or pid}")
                if to_add or index_body is None:
                    lines_idx = cur_body.splitlines()
                    if to_add:
                        lines_idx = [ln for ln in lines_idx if ln.strip() != "- （见 `pages/*.md`）"]
                        nav_pos: int | None = None
                        for li, ln in enumerate(lines_idx):
                            if ln.strip().startswith("## ") and ("导航" in ln or "地图" in ln or "页面" in ln):
                                nav_pos = li
                                break
                        if nav_pos is not None:
                            ins_at = nav_pos + 1
                            while ins_at < len(lines_idx) and not lines_idx[ins_at].strip().startswith("## "):
                                ins_at += 1
                            # Insert before trailing blank lines prior to next heading
                            while ins_at > nav_pos + 1 and not lines_idx[ins_at - 1].strip():
                                ins_at -= 1
                            lines_idx[ins_at:ins_at] = to_add
                        else:
                            if lines_idx and lines_idx[-1].strip():
                                lines_idx.append("")
                            lines_idx.append("## 页面导航地图")
                            lines_idx.extend(to_add)
                    synced_body = "\n".join(lines_idx).strip() + "\n"
                    index_path.write_text(render_frontmatter(cur_meta, synced_body), encoding="utf-8")
            except Exception:
                pass

        # Write macros.py
        n_macros = 0
        if final_macro_code is not None:
            if deprecated_re.search(final_macro_code):
                warnings.append("macros.py 含已废弃语法/硬编码坐标或特定输入法品牌，建议改用纯触控语义写法。")
            mpath = app_dir / "macros.py"
            mpath.write_text(final_macro_code, encoding="utf-8")
            n_macros = len(inspect_macros_source(final_macro_code)["functions"])
        elif (app_dir / "macros.py").is_file():
            n_macros = len(inspect_macros_source((app_dir / "macros.py").read_text(encoding="utf-8"))["functions"])

        res_payload: dict[str, Any] = {
            "ok": True,
            "slug": safe,
            "app_name": meta["app_name"],
            "dir": str(app_dir),
            "written_pages": written_pages,
            "total_pages": len(list(pages_dir.glob("*.md"))),
            "n_macros": n_macros,
        }
        if warnings:
            res_payload["warnings"] = warnings
        return res_payload

    # ------------------------------------------------------------------
    # Hybrid Search Helpers (Weighted BM25 + 2-gram + Decision Funnel)
    # ------------------------------------------------------------------

    def _hybrid_rank_candidates(
        self,
        goal: str,
        candidates: list[dict[str, Any]],
        *,
        criteria: str,
        use_decision_rerank: bool = True,
        semantic_threshold: float = 0.50,
    ) -> list[dict[str, Any]]:
        """Two-stage funnel:
        1. Weighted Field BM25 + CJK 2-gram (0ms, $0).
        2. Decision-2 semantic scoring:
           - If len(candidates) <= 60: score ALL candidates (captures zero-lexical-overlap synonyms!).
           - If len(candidates) > 60: take BM25 Top-50 (plus high-level hubs up to 60) -> Decision-2.
        """
        if not candidates:
            return []
        if not goal.strip():
            return list(candidates)

        bm25_docs = [c["bm25_doc"] for c in candidates]
        ranked_bm25 = _weighted_bm25_rank(goal, bm25_docs)
        bm25_map = {idx: score for idx, score in ranked_bm25}

        if len(candidates) <= SEMANTIC_FULL_SCAN_LIMIT:
            shortlist_indices = [idx for idx, _ in ranked_bm25]
        else:
            shortlist_indices = [idx for idx, _ in ranked_bm25[:50]]
            # Also ensure root/hub pages with empty parent aren't missed (up to 60 total)
            seen_s = set(shortlist_indices)
            for idx, c in enumerate(candidates):
                if len(shortlist_indices) >= SEMANTIC_FULL_SCAN_LIMIT:
                    break
                if idx not in seen_s and c.get("is_hub"):
                    shortlist_indices.append(idx)
                    seen_s.add(idx)

        sem_scores: dict[int, float] = {}
        sem_ok = False
        if use_decision_rerank and self.decision_client is not None and len(shortlist_indices) >= 1:
            cards = [candidates[idx]["semantic_card"] for idx in shortlist_indices]
            try:
                _kept, meta = decision_filter(
                    self.decision_client,
                    cards,
                    criteria,
                    threshold=semantic_threshold,
                    model=self.decision_model,
                    recorder=self.recorder,
                )
                if meta.get("api_ok") and len(meta.get("scores") or []) == len(shortlist_indices):
                    sem_ok = True
                    for idx, sc in zip(shortlist_indices, meta["scores"]):
                        sem_scores[idx] = float(sc)
            except Exception:
                sem_ok = False

        scored_rows: list[tuple[int, int, float, float]] = []
        for idx in shortlist_indices:
            bm = bm25_map.get(idx, 0.0)
            sm = sem_scores.get(idx, 0.0) if sem_ok else 0.0
            sem_hit = 1 if (sem_ok and sm >= semantic_threshold) else 0
            scored_rows.append((sem_hit, idx, sm, bm))

        if sem_ok:
            # Semantic hits first (by semantic score, then BM25); then non-hits by BM25 + semantic
            scored_rows.sort(key=lambda r: (-r[0], -round(r[2], 3), -r[3], r[1]))
        else:
            scored_rows.sort(key=lambda r: (-r[3], r[1]))

        out: list[dict[str, Any]] = []
        for sem_hit, idx, sm, bm in scored_rows:
            item = dict(candidates[idx])
            item["_bm25"] = bm
            item["_semantic"] = round(sm, 4) if sem_ok else None
            item["_sem_hit"] = bool(sem_hit)
            out.append(item)
        return out

    def _assemble_macro_payload(
        self,
        macros_info: dict[str, Any],
        *,
        requested_names: list[str] | None = None,
        matched_names: list[str] | None = None,
        include_macros: bool = False,
        outline_only: bool = False,
    ) -> dict[str, Any]:
        """Single-source-of-truth AST unboxing: auto-inline short files, slice on demand for long files."""
        funcs: list[dict[str, Any]] = list(macros_info.get("functions") or [])
        if not funcs:
            return {"macros_mode": "none", "macros_catalog": [], "macros_source": ""}

        catalog = [
            {
                "name": f["name"],
                "call": f["call"],
                "signature": f["signature"],
                "doc": f["doc_first_line"],
            }
            for f in funcs
        ]

        if outline_only and not include_macros and not requested_names:
            return {"macros_mode": "catalog", "macros_catalog": catalog, "macros_source": ""}

        # Explicit requested function names (supports both "search" and "settings.search" / "macros.settings.search")
        if requested_names:
            want = {n.split(".")[-1].strip() for n in requested_names if n.strip()}
            picked = [f for f in funcs if f["name"] in want]
            if picked:
                return {
                    "macros_mode": "sliced_source",
                    "macros_catalog": catalog,
                    "macros_source": "\n\n".join(f["source"] for f in picked),
                }

        # Short macro file (<= 30 effective lines & <= 3 functions) OR explicit `include_macros=True`
        if include_macros or macros_info.get("is_short"):
            return {
                "macros_mode": "full_source",
                "macros_catalog": catalog,
                "macros_source": macros_info.get("raw_source", ""),
            }

        # Long macro file with goal-matched macros -> AST slice only matched functions!
        if matched_names:
            want = set(matched_names)
            picked = [f for f in funcs if f["name"] in want]
            if picked:
                return {
                    "macros_mode": "sliced_source",
                    "macros_catalog": catalog,
                    "macros_source": "\n\n".join(f["source"] for f in picked),
                }

        return {"macros_mode": "catalog", "macros_catalog": catalog, "macros_source": ""}

    # ------------------------------------------------------------------
    # Query Entrypoint: App Overview / App Hybrid Search / Direct Page / Global Search
    # ------------------------------------------------------------------

    def _query_device_macros(
        self,
        *,
        macros: list[str] | None = None,
        include_macros: bool = True,
        outline_only: bool = False,
    ) -> dict[str, Any]:
        if self.device_macros_path.is_file():
            src = self.device_macros_path.read_text(encoding="utf-8")
            source_kind = str(self.device_macros_path)
        else:
            from toco.tools.script_sandbox import DEFAULT_BUILTIN_MACROS

            src = "\n\n".join(DEFAULT_BUILTIN_MACROS.values())
            source_kind = "builtin_defaults"

        info = inspect_macros_source(src, namespace_prefix="macros")
        mp = self._assemble_macro_payload(
            info,
            requested_names=macros,
            include_macros=(include_macros or not macros) and not outline_only,
            outline_only=outline_only,
        )
        return {
            "found": True,
            "tier": "device_macros",
            "app_name": "设备级全局宏 (_device)",
            "slug": "_device",
            "source_file": source_kind,
            **mp,
        }

    def _query_folder_app(
        self,
        entry: dict[str, Any],
        *,
        goal: str = "",
        pages: list[str] | None = None,
        macros: list[str] | None = None,
        include_macros: bool = False,
        include_atlas: bool = False,
        outline_only: bool = False,
        top_k: int = 3,
        use_decision_rerank: bool = True,
    ) -> dict[str, Any]:
        all_pages: dict[str, dict[str, Any]] = entry["pages"]
        macros_info: dict[str, Any] = entry["macros_info"]
        funcs: list[dict[str, Any]] = list(macros_info.get("functions") or [])

        # Mode A: Explicit direct page read (0 external API calls!)
        if pages:
            selected_pages: list[dict[str, Any]] = []
            missing_pages: list[str] = []
            for raw_pid in pages:
                key = raw_pid.strip()
                pg = all_pages.get(key) or all_pages.get(_safe_slug(key))
                if pg is None:
                    # Also tolerate matching by title/alias
                    kl = key.lower()
                    for cand in all_pages.values():
                        if kl == cand["title"].lower() or kl in [a.lower() for a in cand["aliases"]]:
                            pg = cand
                            break
                if pg is None:
                    missing_pages.append(raw_pid)
                else:
                    row = {
                        "id": pg["id"],
                        "title": pg["title"],
                        "breadcrumb": pg["breadcrumb"],
                        "parent_chain": pg["parent_chain"],
                        "summary": pg["summary"],
                    }
                    if not outline_only:
                        row["content"] = pg["content"]
                    selected_pages.append(row)

            mp = self._assemble_macro_payload(
                macros_info,
                requested_names=macros,
                include_macros=include_macros,
                outline_only=outline_only,
            )
            return {
                "found": True,
                "tier": "app_folder",
                "mode": "direct_pages",
                "slug": entry["slug"],
                "dir": entry["dir"],
                "app_name": entry["app_name"],
                "aliases": entry["aliases"],
                "macro_namespace": f"macros.{entry['primary_macro_ns']}",
                "user_tips": entry["user_tips"],
                "pages": selected_pages,
                "missing_pages": missing_pages,
                **mp,
                "atlas_files": entry["atlas_files"] if include_atlas else [],
            }

        # Mode B: Hybrid search within App when `goal` is provided
        if goal.strip():
            candidates: list[dict[str, Any]] = []
            for pg in all_pages.values():
                aliases_str = " ".join(pg["aliases"])
                candidates.append(
                    {
                        "kind": "page",
                        "ref": pg,
                        "is_hub": not bool(pg["parent"]),
                        "bm25_doc": {
                            "high": f"{pg['id']} {pg['title']} {aliases_str}",
                            "mid": f"{pg['breadcrumb']} {pg['summary']} {_extract_headings(pg['content'])}",
                            "low": pg["content"],
                        },
                        "semantic_card": (
                            f"[page:{pg['id']}] {pg['title']} | 路径: {pg['breadcrumb']}"
                            + (f" | 摘要: {pg['summary']}" if pg["summary"] else "")
                            + (f" | 别名: {', '.join(pg['aliases'])}" if pg["aliases"] else "")
                        ),
                    }
                )
            for fn in funcs:
                candidates.append(
                    {
                        "kind": "macro",
                        "ref": fn,
                        "is_hub": False,
                        "bm25_doc": {
                            "high": f"{fn['name']} {fn['call']}",
                            "mid": f"{fn['signature']} {fn['doc']}",
                            "low": fn["source"],
                        },
                        "semantic_card": f"[macro:{fn['call']}] {fn['signature']} — {fn['doc_first_line']}",
                    }
                )

            eff_top_k = max(1, int(top_k))
            # Short-circuit unnecessary Decision rerank when all pages & short macros will be returned anyway
            need_rerank = bool(
                use_decision_rerank
                and (len(all_pages) > eff_top_k or (len(funcs) > 0 and not bool(macros_info.get("is_short", True))))
            )
            ranked = self._hybrid_rank_candidates(
                goal,
                candidates,
                criteria=f"在「{entry['app_name']}」中为完成任务「{goal}」，哪些页面路书或透明宏有直接帮助",
                use_decision_rerank=need_rerank,
            )

            ranked_pages = [r for r in ranked if r["kind"] == "page"]
            ranked_macros = [r for r in ranked if r["kind"] == "macro"]
            top_pages: list[dict[str, Any]] = []
            for r in ranked_pages[:eff_top_k]:
                pg = r["ref"]
                row = {
                    "id": pg["id"],
                    "title": pg["title"],
                    "breadcrumb": pg["breadcrumb"],
                    "parent_chain": pg["parent_chain"],
                    "summary": pg["summary"],
                }
                if not outline_only:
                    row["content"] = pg["content"]
                top_pages.append(row)

            related_outline = [
                {
                    "id": r["ref"]["id"],
                    "title": r["ref"]["title"],
                    "breadcrumb": r["ref"]["breadcrumb"],
                    "summary": r["ref"]["summary"],
                }
                for r in ranked_pages[eff_top_k : eff_top_k + 5]
            ]

            matched_macro_names = [
                r["ref"]["name"]
                for r in ranked_macros[:3]
                if r.get("_sem_hit") or float(r.get("_bm25") or 0.0) > 0.0
            ]
            mp = self._assemble_macro_payload(
                macros_info,
                requested_names=macros,
                matched_names=matched_macro_names,
                include_macros=include_macros,
                outline_only=outline_only,
            )

            return {
                "found": True,
                "tier": "app_folder",
                "mode": "hybrid_search",
                "slug": entry["slug"],
                "dir": entry["dir"],
                "app_name": entry["app_name"],
                "aliases": entry["aliases"],
                "macro_namespace": f"macros.{entry['primary_macro_ns']}",
                "user_tips": entry["user_tips"],
                "index_md": entry["index_md"] if len(entry["index_md"]) <= 1800 else entry["index_md"][:1800] + "\n...",
                "pages": top_pages,
                "related_pages_outline": related_outline,
                "total_pages": len(all_pages),
                **mp,
                "atlas_files": entry["atlas_files"] if include_atlas else [],
            }

        # Mode C: Overview query (`query_roadbook(app="Settings")`)
        page_directory = [
            {
                "id": pg["id"],
                "title": pg["title"],
                "breadcrumb": pg["breadcrumb"],
                "summary": pg["summary"],
            }
            for pg in all_pages.values()
        ]
        mp = self._assemble_macro_payload(
            macros_info,
            requested_names=macros,
            include_macros=include_macros,
            outline_only=outline_only,
        )
        return {
            "found": True,
            "tier": "app_folder",
            "mode": "overview",
            "slug": entry["slug"],
            "dir": entry["dir"],
            "app_name": entry["app_name"],
            "aliases": entry["aliases"],
            "macro_namespace": f"macros.{entry['primary_macro_ns']}",
            "user_tips": entry["user_tips"],
            "index_md": entry["index_md"],
            "pages_directory": page_directory,
            "total_pages": len(all_pages),
            **mp,
            "atlas_files": entry["atlas_files"] if include_atlas else [],
        }

    def _query_global_search(
        self,
        goal: str,
        *,
        outline_only: bool = False,
        top_k: int = 3,
        use_decision_rerank: bool = True,
    ) -> dict[str, Any]:
        """Cross-App global hybrid search across all `apps/*`, tips, macros, legacy hot, and warm traces."""
        candidates: list[dict[str, Any]] = []
        apps = self._iter_app_folders()

        for entry in apps:
            slug = entry["slug"]
            aname = entry["app_name"]
            alias_str = " ".join(entry["aliases"])
            # Index user tips as high-priority searchable entries
            for tip in entry["user_tips"]:
                candidates.append(
                    {
                        "kind": "user_tip",
                        "app_slug": slug,
                        "app_name": aname,
                        "ref": {"tip": tip},
                        "is_hub": True,
                        "bm25_doc": {"high": f"{aname} {alias_str} {tip}", "mid": "用户个人经验", "low": ""},
                        "semantic_card": f"[tip:{aname}] 用户个人经验：{tip}",
                    }
                )
            # Index all pages
            for pg in entry["pages"].values():
                palias = " ".join(pg["aliases"])
                candidates.append(
                    {
                        "kind": "page",
                        "app_slug": slug,
                        "app_name": aname,
                        "ref": pg,
                        "is_hub": not bool(pg["parent"]),
                        "bm25_doc": {
                            "high": f"{aname} {alias_str} {pg['id']} {pg['title']} {palias}",
                            "mid": f"{pg['breadcrumb']} {pg['summary']} {_extract_headings(pg['content'])}",
                            "low": pg["content"],
                        },
                        "semantic_card": (
                            f"[page:{aname}/{pg['id']}] {pg['title']} | 路径: {pg['breadcrumb']}"
                            + (f" | 摘要: {pg['summary']}" if pg["summary"] else "")
                            + (f" | 别名: {', '.join(pg['aliases'])}" if pg["aliases"] else "")
                        ),
                    }
                )
            # Index all macros
            for fn in entry["macros_info"].get("functions") or []:
                candidates.append(
                    {
                        "kind": "macro",
                        "app_slug": slug,
                        "app_name": aname,
                        "ref": fn,
                        "is_hub": False,
                        "bm25_doc": {
                            "high": f"{aname} {alias_str} {fn['name']} {fn['call']}",
                            "mid": f"{fn['signature']} {fn['doc']}",
                            "low": fn["source"],
                        },
                        "semantic_card": f"[macro:{aname}/{fn['call']}] {fn['signature']} — {fn['doc_first_line']}",
                    }
                )

        # Also include warm traces from apps not yet promoted to folder roadbooks
        folder_pkgs = {pk.lower() for e in apps for pk in e["packages"]}
        for p in sorted(self.traces_dir.glob("*.jsonl")):
            rows = []
            for raw in p.read_text(encoding="utf-8").splitlines():
                if raw.strip():
                    try:
                        rows.append(json.loads(raw))
                    except Exception:
                        continue
            if not rows:
                continue
            pkg = str(rows[-1].get("package") or "").lower()
            if pkg and pkg in folder_pkgs:
                continue
            for t in rows[-3:]:
                aname = str(t.get("app") or p.stem)
                t_goal = str(t.get("goal") or "")
                t_path = " -> ".join(t.get("path") or [])
                candidates.append(
                    {
                        "kind": "warm_trace",
                        "app_slug": p.stem,
                        "app_name": aname,
                        "ref": t,
                        "is_hub": False,
                        "bm25_doc": {"high": f"{aname} {t_goal}", "mid": t_path, "low": " ".join(t.get("notes") or [])},
                        "semantic_card": f"[warm:{aname}] 历史目标: {t_goal} | 路径: {t_path}",
                    }
                )

        if not candidates:
            return {"found": False, "tier": "global_search", "goal": goal, "hits": [], "message": "知识库当前为空。"}

        ranked = self._hybrid_rank_candidates(
            goal,
            candidates,
            criteria=f"跨全部 App 检索，哪些页面路书、用户经验或透明宏对完成任务「{goal}」有直接帮助",
            use_decision_rerank=use_decision_rerank,
        )

        # Keep genuinely relevant hits only — NEVER force-backfill unrelated apps when nothing matched!
        sem_used = any(r.get("_semantic") is not None for r in ranked)
        if sem_used:
            meaningful = [
                r
                for r in ranked
                if r.get("_sem_hit")
                or (float(r.get("_semantic") or 0.0) >= 0.35 and float(r.get("_bm25") or 0.0) >= 1.5)
            ]
        else:
            meaningful = [r for r in ranked if float(r.get("_bm25") or 0.0) > 0.0]

        eff_top_k = max(1, int(top_k))
        hits: list[dict[str, Any]] = []
        for r in meaningful[:eff_top_k]:
            kind = r["kind"]
            ref = r["ref"]
            item: dict[str, Any] = {
                "kind": kind,
                "app_slug": r["app_slug"],
                "app_name": r["app_name"],
            }
            if kind == "page":
                item.update(
                    {
                        "page_id": ref["id"],
                        "title": ref["title"],
                        "breadcrumb": ref["breadcrumb"],
                        "summary": ref["summary"],
                    }
                )
                if not outline_only:
                    item["content"] = ref["content"]
            elif kind == "macro":
                item.update({"call": ref["call"], "signature": ref["signature"], "doc": ref["doc_first_line"]})
                if not outline_only:
                    item["source"] = ref["source"]
            elif kind == "user_tip":
                item["tip"] = ref["tip"]
            elif kind == "warm_trace":
                item.update({"goal": ref.get("goal"), "path": ref.get("path"), "notes": ref.get("notes")})
            hits.append(item)

        more_outline = [
            {
                "kind": r["kind"],
                "app_slug": r["app_slug"],
                "app_name": r["app_name"],
                "label": r["semantic_card"],
            }
            for r in meaningful[eff_top_k : eff_top_k + 5]
        ]

        return {
            "found": bool(hits),
            "tier": "global_search",
            "goal": goal,
            "hits": hits,
            "more_outline": more_outline,
        }

    # ------------------------------------------------------------------
    # L1 Warm Memory Fallback
    # ------------------------------------------------------------------

    def _load_warm_traces(self, app: str) -> list[dict[str, Any]]:
        q = app.strip().lower()
        if not q:
            return []
        matched: list[dict[str, Any]] = []
        for p in sorted(self.traces_dir.glob("*.jsonl")):
            stem_l = p.stem.lower()
            rows: list[dict[str, Any]] = []
            for raw in p.read_text(encoding="utf-8").splitlines():
                if not raw.strip():
                    continue
                try:
                    rows.append(json.loads(raw))
                except Exception:
                    continue
            if not rows:
                continue
            sample_app = str(rows[-1].get("app") or "").lower()
            sample_pkg = str(rows[-1].get("package") or "").lower()
            if any(
                q == c or (len(q) >= 2 and q in c) or (len(c) >= 2 and c in q)
                for c in (stem_l, sample_app, sample_pkg)
                if c
            ):
                matched.extend(rows)
        return matched

    def query_roadbook(
        self,
        app: str | None = None,
        goal: str = "",
        *,
        pages: list[str] | None = None,
        macros: list[str] | None = None,
        include_macros: bool = False,
        include_atlas: bool = False,
        outline_only: bool = False,
        top_k_nodes: int = 3,
        use_decision_rerank: bool = True,
    ) -> dict[str, Any]:
        """Unified Roadbook Query & Hybrid Search:
        - `app="_device"`: inspect transparent device-level macros (`device_macros.py`).
        - `app=None` or `"*"` with `goal`: cross-App global hybrid search.
        - `app=None` without `goal`: list all available roadbooks and warm trace apps.
        - `app=<name>`: Folder Roadbook (`apps/<slug>/`) -> L1 Warm Memory.
        """
        app_q = str(app or "").strip()

        if app_q.lower() in ("_device", "device", "device_macros"):
            return self._query_device_macros(
                macros=macros,
                include_macros=include_macros or not macros,
                outline_only=outline_only,
            )

        if not app_q or app_q == "*":
            if goal.strip():
                return self._query_global_search(
                    goal,
                    outline_only=outline_only,
                    top_k=top_k_nodes,
                    use_decision_rerank=use_decision_rerank,
                )
            listing = self.list_apps()
            return {"found": True, "tier": "catalog", **listing}

        # 1. Try v3 Folder-Based App Roadbook (`knowledge_base/apps/<slug>/`)
        folder_app = self._find_app_folder(app_q)
        if folder_app is not None:
            return self._query_folder_app(
                folder_app,
                goal=goal,
                pages=pages,
                macros=macros,
                include_macros=include_macros,
                include_atlas=include_atlas,
                outline_only=outline_only,
                top_k=top_k_nodes,
                use_decision_rerank=use_decision_rerank,
            )

        # 2. Fallback to L1 Warm Memory (auto-recorded L0 cold traces)
        traces = self._load_warm_traces(app_q)
        if traces:
            trace_docs = [
                f"{t.get('goal', '')} {' '.join(t.get('path') or [])} {' '.join(t.get('notes') or [])}"
                for t in traces
            ]
            if goal.strip():
                ranked = _bm25_rank(goal, trace_docs)
                cand_traces = [traces[idx] for idx, _ in ranked[: min(6, len(traces))]]
            else:
                cand_traces = list(reversed(traces))[:3]

            if use_decision_rerank and self.decision_client is not None and len(cand_traces) > 2 and goal.strip():
                str_list = [f"目标:{t['goal']} | 路径:{' -> '.join(t['path'])}" for t in cand_traces]
                kept, _ = decision_filter(
                    self.decision_client,
                    str_list,
                    f"对完成「{goal}」最有参考价值的历史操作路径",
                    model=self.decision_model,
                    recorder=self.recorder,
                )
                picked = [t for t, s in zip(cand_traces, str_list) if s in set(kept)][:2]
                top_traces = picked or cand_traces[:2]
            else:
                top_traces = cand_traces[:2]

            lines = []
            for t in top_traces:
                part = f"[{t.get('ts', '')}] 目标: {t.get('goal', '')} | 路径: {' -> '.join(t.get('path') or [])}"
                if t.get("notes"):
                    part += f" | 备注: {'; '.join(t['notes'])}"
                if t.get("pitfalls"):
                    part += f" | 坑点: {'; '.join(t['pitfalls'])}"
                lines.append(part)

            promotion_suggested = len(traces) >= self.promotion_threshold
            return {
                "found": True,
                "tier": "warm_memory",
                "app_name": top_traces[0].get("app", app_q),
                "trace_count": len(traces),
                "warm_summary": "\n".join(lines),
                "traces": top_traces,
                "promotion_suggested": promotion_suggested,
                "promotion_hint": (
                    f"该 App 已累计成功使用 {len(traces)} 次，可按需调用 `save_app_roadbook` 沉淀为目录化热路书与透明宏。"
                    if promotion_suggested
                    else None
                ),
            }

        return {
            "found": False,
            "tier": "none",
            "app_name": app_q,
            "message": f"未找到「{app_q}」的路书或历史温记忆（完全陌生 App；完成后系统将自动 0 成本暂存轨迹）。",
        }

    def list_apps(self) -> dict[str, Any]:
        """List all folder-based App roadbooks and warm trace apps."""
        folder_apps = [
            {
                "slug": e["slug"],
                "app_name": e["app_name"],
                "aliases": e["aliases"],
                "macro_namespace": f"macros.{e['primary_macro_ns']}",
                "n_pages": len(e["pages"]),
                "n_macros": len(e["macros_info"].get("functions") or []),
                "n_user_tips": len(e["user_tips"]),
            }
            for e in self._iter_app_folders()
        ]
        warm_apps = []
        for p in sorted(self.traces_dir.glob("*.jsonl")):
            lines = [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                try:
                    last = json.loads(lines[-1])
                except Exception:
                    last = {}
                warm_apps.append(
                    {
                        "package": last.get("package", p.stem),
                        "app_name": last.get("app", p.stem),
                        "trace_count": len(lines),
                        "promotion_ready": len(lines) >= self.promotion_threshold,
                    }
                )
        return {
            "device_macros_custom": self.device_macros_path.is_file(),
            "apps": folder_apps,
            "warm": warm_apps,
        }
