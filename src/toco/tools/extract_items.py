"""Universal Decision-2 + Mac Vision OCR offline & list-extraction primitives (v5.2).

Provides:
  - `ocr_text`: Local Mac Vision OCR -> deduplicated natural reading paragraphs (`list[str]`).
  - `extract_items` + `ItemDeduper`: Cross-App universal list/card extraction via
    Mac OCR + Decision-2 parallel binary adjacency (`in_list` + `same_card`, <=55 q/chunk)
    + Union-Find + 8-band cross-page dedup. Works on e-commerce, social feeds, settings, mail, etc.
  - `decision_filter`: 1-shot pure-text Decision-2 batch filtering over items or strings.
  - `decision_pick_images`: On-demand Decision-2 image selection + automatic 3x3 (max 9-up) collaging.
  - `decision_ask` / `decision_choose`: Explicit single question / multi-choice primitives.
  - `distill`: Transparent polymorphic pipeline (`ocr_text` -> `decision_filter` + `decision_pick_images`).
"""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import math
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageFont

from toco.models.gateway import DECISION_INPUT_PRICE_PER_MILLION, DecisionClient
from toco.tools.direct_coord import POPUP_GUARD_DEFAULT_THRESHOLD, POPUP_GUARD_QUESTIONS
from toco.tools.locate import _parse_choice, _parse_noul, img_part
from toco.tools.ocr_engine import OcrRunner, run_ocr
from toco.tools.recorder import RunRecorder
from toco.tools.stitch import compute_scroll_deltas


@dataclass
class ExtractedItem:
    """Universal extracted list item/card supporting both attribute (`item.xy`) and dict (`item['xy']`) access."""

    id: int
    text: str
    bbox: list[float]
    xy: list[float]
    n_blocks: int = 1
    edge_clipped: str | None = None
    global_y_px: float | None = None
    page_index: int = 0
    block_ids: list[str] = field(default_factory=list)

    def __getitem__(self, key: str) -> Any:
        if hasattr(self, key):
            return getattr(self, key)
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "bbox": list(self.bbox),
            "xy": list(self.xy),
            "n_blocks": self.n_blocks,
            "edge_clipped": self.edge_clipped,
            "global_y_px": self.global_y_px,
            "page_index": self.page_index,
        }


def _to_pil_and_path(
    src: Image.Image | str | Path,
    tmp_dir: Path,
    idx: int,
) -> tuple[Image.Image, Path]:
    if isinstance(src, Image.Image):
        im = src.convert("RGB")
        p = tmp_dir / f"in_{idx:03d}.png"
        im.save(p)
        return im, p
    p = Path(src)
    im = Image.open(p).convert("RGB")
    return im, p


def _is_two_column_layout(blocks: list[dict[str, Any]]) -> bool:
    """Detect generic 2-column split layout (center vertical gutter near x=0.50)."""
    content = [
        b
        for b in blocks
        if 0.05 < 0.5 * (float(b.get("y0", 0.0)) + float(b.get("y1", 0.0))) < 0.94
        and str(b.get("text") or "").strip()
    ]
    if len(content) < 6:
        return False
    left = sum(1 for b in content if float(b.get("x1", 0.0)) <= 0.515)
    right = sum(1 for b in content if float(b.get("x0", 1.0)) >= 0.485)
    spanning = sum(1 for b in content if float(b.get("x0", 0.0)) < 0.45 and float(b.get("x1", 0.0)) > 0.55)
    return left >= 3 and right >= 3 and (spanning / float(len(content))) <= 0.20


def _blocks_to_paragraphs(
    blocks: list[dict[str, Any]],
    *,
    annotate_low_conf: bool = True,
) -> list[str]:
    """Merge OCR blocks into clean natural reading lines / paragraphs.

    - Uses block-height-relative vertical tolerance so tall longshots (e.g. 3730px) never merge distant rows.
    - Detects 2-column layouts and forbids merging left-column & right-column blocks across the center gutter.
    - Flags suspiciously low-confidence OCR blocks (`0 < conf <= 0.35`) with `[low_conf]` for visual verification.
    """
    if not blocks:
        return []
    two_col = _is_two_column_layout(blocks)
    ordered = sorted(blocks, key=lambda b: (float(b.get("y0", 0.0)), float(b.get("x0", 0.0))))
    lines: list[dict[str, Any]] = []
    for b in ordered:
        txt = str(b.get("text") or "").replace("\n", " ").strip()
        if not txt:
            continue
        raw_conf = b.get("conf") if b.get("conf") is not None else b.get("confidence")
        if annotate_low_conf and raw_conf is not None:
            try:
                conf = float(raw_conf)
                if 0.0 < conf <= 0.35:
                    txt = f"{txt} [low_conf]"
            except (TypeError, ValueError):
                pass
        y0, y1 = float(b.get("y0", 0.0)), float(b.get("y1", 0.0))
        x0, x1 = float(b.get("x0", 0.0)), float(b.get("x1", 0.0))
        yc = 0.5 * (y0 + y1)
        bh = max(0.002, y1 - y0)

        merged_into_prev = False
        if lines:
            prev = lines[-1]
            prev_h = max(0.002, float(prev["y1"]) - float(prev["y0"]))
            avg_h = 0.5 * (bh + prev_h)
            y_tol = min(0.015, max(0.0025, 0.65 * avg_h))
            x_gap = x0 - float(prev["x1"])
            max_x_gap = min(0.07, max(0.025, 2.5 * avg_h))
            cross_gutter = two_col and (float(prev["x1"]) <= 0.515 and x0 >= 0.485)
            if (
                not cross_gutter
                and abs(yc - float(prev["yc"])) <= y_tol
                and x_gap >= -0.02
                and x_gap <= max_x_gap
            ):
                prev["parts"].append((x0, txt))
                prev["y0"] = min(float(prev["y0"]), y0)
                prev["y1"] = max(float(prev["y1"]), y1)
                prev["x1"] = max(float(prev["x1"]), x1)
                prev["yc"] = 0.5 * (float(prev["y0"]) + float(prev["y1"]))
                merged_into_prev = True
        if not merged_into_prev:
            lines.append({"y0": y0, "y1": y1, "x0": x0, "x1": x1, "yc": yc, "parts": [(x0, txt)]})

    paragraphs: list[str] = []
    for ln in lines:
        ln["parts"].sort(key=lambda t: t[0])
        merged = " ".join(p[1] for p in ln["parts"]).strip()
        if merged:
            paragraphs.append(merged)
    return paragraphs


def ocr_text(
    images: Image.Image | str | Path | list[Image.Image | str | Path],
    *,
    ocr_runner: OcrRunner | None = None,
    dedup_lines: bool = True,
    annotate_low_conf: bool = True,
) -> list[str]:
    """Extract clean, reading-order text paragraphs from one or more screenshots/longshots ($0 local OCR).

    Automatically deduplicates exact and near-identical overlapping lines when given multiple consecutive frames.
    """
    seq = images if isinstance(images, list) else [images]
    if not seq:
        return []
    runner = ocr_runner or (lambda ps: run_ocr(ps, purpose="extract"))
    with tempfile.TemporaryDirectory(prefix="toco_ocr_") as td:
        tmp_dir = Path(td)
        paths: list[str] = []
        for idx, src in enumerate(seq):
            _, p = _to_pil_and_path(src, tmp_dir, idx)
            paths.append(str(p))
        ocr_pages, _ = runner(paths)

    # Single-frame OCR: NEVER deduplicate within the same page (avoids dropping valid repeated
    # values like two "0 B" rows, two "颜色" labels, or adjacent dates "2026年10月5日" vs "2026年10月1日").
    # Multi-frame OCR: deduplicate ONLY against the trailing overlap window of the immediately
    # preceding page, and never fuzzy-merge lines that differ solely in numeric digits.
    all_paras: list[str] = []
    if not dedup_lines or len(ocr_pages) <= 1:
        for page in ocr_pages:
            for para in _blocks_to_paragraphs(page.get("blocks") or [], annotate_low_conf=annotate_low_conf):
                all_paras.append(para)
        return all_paras

    def _is_boundary_dup(norm: str, prev_tail: list[str]) -> bool:
        if not prev_tail:
            return False
        if norm in prev_tail:
            return True
        if len(norm) >= 10:
            norm_no_digits = re.sub(r"\d+", "", norm)
            for prev_norm in prev_tail:
                if abs(len(prev_norm) - len(norm)) > max(3, int(len(norm) * 0.15)):
                    continue
                # Never fuzzy-dedup distinct dates/prices/counts whose non-digit skeleton is identical
                if norm_no_digits == re.sub(r"\d+", "", prev_norm) and norm != prev_norm:
                    continue
                if SequenceMatcher(None, prev_norm, norm).ratio() >= 0.90:
                    return True
        return False

    prev_page_norms: list[str] = []
    for page_idx, page in enumerate(ocr_pages):
        page_paras = _blocks_to_paragraphs(page.get("blocks") or [], annotate_low_conf=annotate_low_conf)
        page_norms = [" ".join(p.split()) for p in page_paras]
        if page_idx == 0:
            all_paras.extend(page_paras)
            prev_page_norms = page_norms
            continue
        # Only inspect overlap against the trailing window of the immediately preceding frame
        prev_tail = prev_page_norms[-24:]
        # Skip repeated leading overlap lines (e.g., sticky top bar + overlapped scroll content)
        # while preserving distinct repeated lines deeper in the current page
        overlap_limit = min(len(page_paras), max(12, int(len(page_paras) * 0.65)))
        for idx, (para, norm) in enumerate(zip(page_paras, page_norms)):
            if idx < overlap_limit and _is_boundary_dup(norm, prev_tail):
                continue
            all_paras.append(para)
        prev_page_norms = page_norms
    return all_paras


def format_ocr_table(blocks: list[dict[str, Any]]) -> str:
    lines = []
    for i, b in enumerate(blocks):
        bid = f"B{i + 1:02d}"
        x0 = int(round(float(b["x0"]) * 1000))
        y0 = int(round(float(b["y0"]) * 1000))
        x1 = int(round(float(b["x1"]) * 1000))
        y1 = int(round(float(b["y1"]) * 1000))
        txt = str(b.get("text") or "").replace("\n", " ").strip()
        lines.append(f"[{bid}] (x={x0}..{x1}, y={y0}..{y1}) {txt}")
    return "\n".join(lines)


def build_candidate_edges(blocks: list[dict[str, Any]]) -> list[tuple[int, int, str]]:
    """Build compact, layout-agnostic local adjacency pairs (~1.5N-2.2N undirected edges)."""
    edges: dict[tuple[int, int], str] = {}

    def _add(i: int, j: int, rel: str) -> None:
        if i == j:
            return
        a, b = (i, j) if i < j else (j, i)
        if (a, b) not in edges:
            edges[(a, b)] = rel

    for i, bi in enumerate(blocks):
        x0i, y0i, x1i, y1i = float(bi["x0"]), float(bi["y0"]), float(bi["x1"]), float(bi["y1"])
        xci, yci = 0.5 * (x0i + x1i), 0.5 * (y0i + y1i)

        # 1. Nearest same-row right neighbor
        best_right: tuple[float, float, int] | None = None
        for j, bj in enumerate(blocks):
            if i == j:
                continue
            x0j, y0j, x1j, y1j = float(bj["x0"]), float(bj["y0"]), float(bj["x1"]), float(bj["y1"])
            ycj = 0.5 * (y0j + y1j)
            v_ov = min(y1i, y1j) - max(y0i, y0j)
            if v_ov > -0.005 or abs(ycj - yci) <= 0.015:
                if x0j >= x0i and (x0j > x0i or j > i):
                    dx = max(0.0, x0j - x1i)
                    if dx <= 0.35:
                        cand = (dx, abs(ycj - yci), j)
                        if best_right is None or cand < best_right:
                            best_right = cand
        if best_right is not None:
            _add(i, best_right[2], "right")

        # 2. Nearest 2 below with X proximity (±0.08 pad)
        below: list[tuple[float, float, int]] = []
        for j, bj in enumerate(blocks):
            if i == j:
                continue
            x0j, y0j, x1j, y1j = float(bj["x0"]), float(bj["y0"]), float(bj["x1"]), float(bj["y1"])
            xcj, ycj = 0.5 * (x0j + x1j), 0.5 * (y0j + y1j)
            if ycj <= yci + 0.005:
                continue
            dy = y0j - y1i
            if dy < -0.012 or dy > 0.22:
                continue
            if min(x1i, x1j) + 0.08 >= max(x0i, x0j):
                below.append((max(0.0, dy), abs(xcj - xci), j))
        below.sort()
        for _, _, j in below[:2]:
            _add(i, j, "down")

        # 3. Nearest 1 above with X proximity (±0.08 pad)
        above: list[tuple[float, float, int]] = []
        for j, bj in enumerate(blocks):
            if i == j:
                continue
            x0j, y0j, x1j, y1j = float(bj["x0"]), float(bj["y0"]), float(bj["x1"]), float(bj["y1"])
            xcj, ycj = 0.5 * (x0j + x1j), 0.5 * (y0j + y1j)
            if ycj >= yci - 0.005:
                continue
            dy = y0i - y1j
            if dy < -0.012 or dy > 0.22:
                continue
            if min(x1i, x1j) + 0.08 >= max(x0i, x0j):
                above.append((max(0.0, dy), abs(xcj - xci), j))
        above.sort()
        if above:
            _add(i, above[0][2], "up")

    return [(a, b, rel) for (a, b), rel in sorted(edges.items())]


class ItemDeduper:
    """Cross-page deduplicator using 8-band scroll-delta global Y + text-overlap fallback."""

    def __init__(self, *, y_tol_px: float = 135.0, text_sim_thresh: float = 0.78):
        self.y_tol_px = float(y_tol_px)
        self.text_sim_thresh = float(text_sim_thresh)
        self.page_count: int = 0
        self.cum_dy_px: float = 0.0
        self._last_img: Image.Image | None = None
        self._seen: list[dict[str, Any]] = []

    def filter_new(
        self,
        page_img: Image.Image,
        items: list[ExtractedItem],
    ) -> tuple[list[ExtractedItem], dict[str, Any]]:
        """Update cumulative scroll offset from `page_img` and return only unseen items."""
        h = max(1, page_img.size[1])
        dy_px = 0.0
        overlap_px: int | None = None
        if self._last_img is not None and self._last_img.size == page_img.size:
            delta_info = compute_scroll_deltas([self._last_img, page_img])
            cum_list = delta_info.get("cum_dy_px") or [0, 0]
            ovs = delta_info.get("overlaps") or []
            overlap_px = int(ovs[0]) if ovs else 0
            dy_px = float(cum_list[-1]) if len(cum_list) >= 2 else 0.0
            self.cum_dy_px += dy_px

        page_idx = self.page_count
        self.page_count += 1
        self._last_img = page_img.copy()

        eff_y_tol = max(24.0, self.y_tol_px * (h / 2400.0))
        new_items: list[ExtractedItem] = []
        skipped = 0
        for it in items:
            cy_px = (float(it.xy[1]) / 1000.0) * h
            cx_norm = float(it.xy[0])
            gy = self.cum_dy_px + cy_px
            if isinstance(it.bbox, (list, tuple)) and len(it.bbox) == 4:
                gy0 = self.cum_dy_px + (float(it.bbox[1]) / 1000.0) * h
                gy1 = self.cum_dy_px + (float(it.bbox[3]) / 1000.0) * h
            else:
                gy0, gy1 = gy - 0.5 * eff_y_tol, gy + 0.5 * eff_y_tol
            if gy1 <= gy0:
                gy0, gy1 = gy - 0.5 * eff_y_tol, gy + 0.5 * eff_y_tol
            it.global_y_px = round(gy, 1)
            it.page_index = page_idx

            matched_prev: dict[str, Any] | None = None
            cur_norm_txt = "".join(it.text.split())
            for prev in self._seen:
                same_col = abs(cx_norm - prev["cx_norm"]) < 260.0
                if overlap_px is not None and overlap_px > 0 and same_col:
                    inter = max(0.0, min(gy1, prev["gy1"]) - max(gy0, prev["gy0"]))
                    min_h = max(1.0, min(gy1 - gy0, prev["gy1"] - prev["gy0"]))
                    y_overlap = inter / min_h
                    if abs(gy - prev["gy"]) <= eff_y_tol or y_overlap >= 0.45:
                        matched_prev = prev
                        break
                # Text similarity & clipped-substring fallback (catches non-contiguous jumps or edge clips)
                if len(it.text) >= 8 and len(prev["text"]) >= 8:
                    sim = SequenceMatcher(None, it.text[:80], prev["text"][:80]).ratio()
                    if sim >= self.text_sim_thresh:
                        matched_prev = prev
                        break
                    prev_norm_txt = prev.get("norm_text", "")
                    if same_col and cur_norm_txt and prev_norm_txt:
                        shorter, longer = (
                            (cur_norm_txt, prev_norm_txt)
                            if len(cur_norm_txt) <= len(prev_norm_txt)
                            else (prev_norm_txt, cur_norm_txt)
                        )
                        if len(shorter) >= 10 and shorter in longer:
                            matched_prev = prev
                            break
            if matched_prev is not None:
                # If previous entry was a much shorter clipped fragment, upgrade and emit the fuller item
                if len(it.text) > max(20, int(len(matched_prev["text"]) * 1.4)):
                    matched_prev["text"] = it.text
                    matched_prev["norm_text"] = cur_norm_txt
                    matched_prev["gy"] = gy
                    matched_prev["gy0"] = min(matched_prev["gy0"], gy0)
                    matched_prev["gy1"] = max(matched_prev["gy1"], gy1)
                    new_items.append(it)
                    continue
                skipped += 1
                continue

            self._seen.append(
                {
                    "cx_norm": cx_norm,
                    "gy": gy,
                    "gy0": gy0,
                    "gy1": gy1,
                    "text": it.text,
                    "norm_text": cur_norm_txt,
                }
            )
            new_items.append(it)

        return new_items, {
            "page_index": page_idx,
            "dy_px": round(dy_px, 1),
            "cum_dy_px": round(self.cum_dy_px, 1),
            "overlap_px": overlap_px,
            "dedup_skipped": skipped,
            "total_seen": len(self._seen),
        }


def _record_usage(
    recorder: RunRecorder | None,
    model: str,
    res: dict[str, Any],
    wall_ms: float,
) -> tuple[int, float]:
    api_ok = bool(res.get("api_ok"))
    in_tok = int((res.get("response") or {}).get("usage", {}).get("total_input_tokens", 0)) if api_ok else 0
    cost = in_tok * DECISION_INPUT_PRICE_PER_MILLION / 1_000_000.0
    if recorder is not None:
        recorder.record_model_call(
            model=model,
            endpoint="/v1beta/decisions",
            input_tokens=in_tok,
            output_tokens=0,
            latency_ms=float(res.get("latency_ms", wall_ms)),
            cost_usd=cost,
            api_ok=api_ok,
            http_status=res.get("http_status"),
        )
    return in_tok, cost


def extract_items(
    client: DecisionClient,
    frame: Image.Image | str | Path,
    *,
    dedup: ItemDeduper | None = None,
    skip_bottom_clipped: bool = True,
    max_q_per_call: int = 110,
    resolution: str = "medium",
    model: str = "gemini-decision-2",
    ocr_runner: OcrRunner | None = None,
    recorder: RunRecorder | None = None,
) -> tuple[list[ExtractedItem], dict[str, Any]]:
    """Universal cross-App list/card extractor (Mac OCR + Decision-2 binary adjacency + Union-Find).

    Zero layout/price heuristics: works identically on 2-col e-commerce, 1-col deals,
    social posts/replies, system settings, and email/chat lists.
    """
    t0 = time.perf_counter()
    runner = ocr_runner or (lambda ps: run_ocr(ps, purpose="extract"))
    with tempfile.TemporaryDirectory(prefix="toco_extract_") as td:
        img, img_path = _to_pil_and_path(frame, Path(td), 0)
        ocr_pages, ocr_ms = runner([str(img_path)])

    blocks = (ocr_pages[0].get("blocks") or []) if ocr_pages else []
    if not blocks:
        return [], {
            "api_ok": True,
            "api_calls": 0,
            "ocr_ms": ocr_ms,
            "n_blocks": 0,
            "n_items": 0,
            "input_tokens": 0,
            "cost_usd": 0.0,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    ocr_table = format_ocr_table(blocks)
    cand_edges = build_candidate_edges(blocks)

    shared_input = [
        {
            "type": "text",
            "text": (
                "手机列表截图 + OCR文字块清单(0..1000归一化坐标)。"
                "注意：OCR 文字块偶有少量识字误差、形近错字或漏字，请始终以截图实际视觉内容和排版位置为准进行归类。\n"
                "请结合截图视觉排版判断两类是非题：\n"
                "1. 「Bxx属主体列表项?」：是否属于页面主体列表/信息流中的卡片或条目文字（包括该卡片配图上的标签文字）；"
                "状态栏、顶部搜索栏、筛选排序标签、频道宫格/活动横幅、底部导航栏、输入框、分隔栏按钮(如推荐/更多/查看全部)一律判否。\n"
                "2. 「Bxx与Byy同卡?」：两块文字在截图中是否属于同一张独立条目/卡片。\n\n"
                + ocr_table
            ),
        },
        img_part(img, resolution),
    ]

    q_items: list[tuple[str, dict[str, Any]]] = []
    for i in range(len(blocks)):
        q_items.append((f"n_{i}", {"type": "noul", "instructions": f"B{i + 1:02d}属主体列表项?"}))
    for e_idx, (a, b, _rel) in enumerate(cand_edges):
        q_items.append((f"e_{e_idx}", {"type": "noul", "instructions": f"B{a + 1:02d}与B{b + 1:02d}同卡?"}))

    chunks = [dict(q_items[s : s + max_q_per_call]) for s in range(0, len(q_items), max_q_per_call)]

    def _call_chunk(ch: dict[str, Any]) -> tuple[dict[str, Any], float]:
        ct0 = time.perf_counter()
        res = client.create_decision({"model": model, "input": shared_input, "questions": ch})
        cms = (time.perf_counter() - ct0) * 1000.0
        return res, cms

    raw_results: list[tuple[dict[str, Any], float]] = []
    if len(chunks) == 1:
        raw_results.append(_call_chunk(chunks[0]))
    else:
        with ThreadPoolExecutor(max_workers=min(3, len(chunks))) as ex:
            raw_results.extend(ex.map(_call_chunk, chunks))

    merged_ans: dict[str, Any] = {}
    total_tokens = 0
    total_cost = 0.0
    all_ok = True
    for res, cms in raw_results:
        tok, cost = _record_usage(recorder, model, res, cms)
        api_ok = bool(res.get("api_ok"))
        ans = (res.get("response") or {}).get("answers") or {} if api_ok else {}
        merged_ans.update(ans)
        total_tokens += tok
        total_cost += cost
        all_ok = all_ok and api_ok

    valid_set: set[int] = set()
    for i in range(len(blocks)):
        p, _ = _parse_noul(merged_ans, f"n_{i}")
        if p is not None and p >= 0.50:
            valid_set.add(i)

    parent = {i: i for i in valid_set}

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(x: int, y: int) -> None:
        rx, ry = _find(x), _find(y)
        if rx != ry:
            parent[ry] = rx

    pos_edges = 0
    for e_idx, (a, b, rel) in enumerate(cand_edges):
        p, _ = _parse_noul(merged_ans, f"e_{e_idx}")
        # Require slightly stronger confidence on vertical edges to avoid merging stacked cards in 2-col feeds
        edge_thresh = 0.65 if rel in ("down", "up") else 0.50
        if p is not None and p >= edge_thresh:
            pos_edges += 1
            if a in valid_set and b in valid_set:
                _union(a, b)

    comp_map: dict[int, list[int]] = defaultdict(list)
    for i in sorted(valid_set):
        comp_map[_find(i)].append(i)

    raw_items: list[ExtractedItem] = []
    for idxs in comp_map.values():
        sub = [blocks[i] for i in idxs]
        sub.sort(key=lambda b: (round(float(b["y0"]), 2), float(b["x0"])))
        x0 = min(float(b["x0"]) for b in sub)
        y0 = min(float(b["y0"]) for b in sub)
        x1 = max(float(b["x1"]) for b in sub)
        y1 = max(float(b["y1"]) for b in sub)
        cx, cy = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
        # Slightly nudge click target away from bottom-right floating action buttons
        if cx > 0.82 and cy > 0.78:
            cx = 0.68
        text = " | ".join(str(b.get("text") or "").replace("\n", " ").strip() for b in sub)
        y0_n, y1_n = round(y0 * 1000.0, 1), round(y1 * 1000.0, 1)
        edge_clipped = "bottom" if y1_n >= 955.0 else ("top" if y0_n <= 60.0 else None)
        raw_items.append(
            ExtractedItem(
                id=0,
                text=text,
                bbox=[round(x0 * 1000.0, 1), y0_n, round(x1 * 1000.0, 1), y1_n],
                xy=[round(cx * 1000.0, 1), round(cy * 1000.0, 1)],
                n_blocks=len(idxs),
                edge_clipped=edge_clipped,
                block_ids=[f"B{i + 1:02d}" for i in sorted(idxs)],
            )
        )

    raw_items.sort(key=lambda it: (int(it.bbox[1] // 90), it.bbox[0]))
    if skip_bottom_clipped:
        filtered_items = [it for it in raw_items if it.edge_clipped != "bottom"]
        deferred_clipped = len(raw_items) - len(filtered_items)
    else:
        filtered_items = raw_items
        deferred_clipped = 0

    dedup_meta: dict[str, Any] = {}
    if dedup is not None:
        filtered_items, dedup_meta = dedup.filter_new(img, filtered_items)

    for idx, it in enumerate(filtered_items, 1):
        it.id = idx

    return filtered_items, {
        "api_ok": all_ok,
        "api_calls": len(chunks),
        "ocr_ms": ocr_ms,
        "chunks": len(chunks),
        "n_blocks": len(blocks),
        "n_edges": len(cand_edges),
        "pos_edges": pos_edges,
        "n_items": len(filtered_items),
        "deferred_clipped": deferred_clipped,
        "dedup": dedup_meta,
        "input_tokens": total_tokens,
        "cost_usd": round(total_cost, 6),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def _item_to_text(obj: Any) -> str:
    if isinstance(obj, ExtractedItem):
        return obj.text
    if isinstance(obj, dict):
        if "text" in obj:
            return str(obj["text"])
        return " ".join(f"{k}:{v}" for k, v in obj.items())
    return str(obj)


def decision_filter(
    client: DecisionClient,
    items: list[Any],
    criteria: str,
    *,
    threshold: float = 0.55,
    max_q_per_call: int = 80,
    model: str = "gemini-decision-2",
    recorder: RunRecorder | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """1-shot pure-text Decision-2 batch filter over any list of items, dicts, or strings."""
    if not items:
        return [], {"api_ok": True, "api_calls": 0, "input_count": 0, "kept_count": 0, "input_tokens": 0, "cost_usd": 0.0}

    t0 = time.perf_counter()
    lines = [f"[{i + 1:02d}] {_item_to_text(it)[:280]}" for i, it in enumerate(items)]
    shared_input = [
        {
            "type": "text",
            "text": (
                f"筛选条件：{criteria}\n"
                "请逐条判断以下候选项是否满足上述筛选条件（严格遵循排除条件与硬性要求；"
                "注：候选项可能来自 OCR，偶有少量同音/形近错字请结合语义容错）：\n\n"
                + "\n".join(lines)
            ),
        }
    ]
    q_items = [
        (f"f_{i}", {"type": "noul", "instructions": f"条目 [{i + 1:02d}] 是否满足上述筛选条件？"})
        for i in range(len(items))
    ]
    chunks = [dict(q_items[s : s + max_q_per_call]) for s in range(0, len(q_items), max_q_per_call)]

    merged_ans: dict[str, Any] = {}
    tot_tok = 0
    tot_cost = 0.0
    all_ok = True
    for ch in chunks:
        ct0 = time.perf_counter()
        res = client.create_decision({"model": model, "input": shared_input, "questions": ch})
        cms = (time.perf_counter() - ct0) * 1000.0
        tok, cost = _record_usage(recorder, model, res, cms)
        tot_tok += tok
        tot_cost += cost
        if res.get("api_ok"):
            merged_ans.update((res.get("response") or {}).get("answers") or {})
        else:
            all_ok = False

    kept: list[Any] = []
    scores: list[float] = []
    for i, it in enumerate(items):
        s, _ = _parse_noul(merged_ans, f"f_{i}")
        sf = round(float(s), 4) if s is not None else 0.0
        scores.append(sf)
        if sf >= threshold:
            kept.append(it)

    return kept, {
        "api_ok": all_ok,
        "api_calls": len(chunks),
        "input_count": len(items),
        "kept_count": len(kept),
        "scores": scores,
        "input_tokens": tot_tok,
        "cost_usd": round(tot_cost, 6),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def _pack_collages(images: list[Image.Image], max_per_grid: int = 9, cell_max_h: int = 1080) -> list[Image.Image]:
    """Pack picked screenshots into compact grid collages (at most 3x3 = 9 per collage, zero wasted rows)."""
    if not images:
        return []
    out: list[Image.Image] = []
    for start in range(0, len(images), max_per_grid):
        batch = images[start : start + max_per_grid]
        n = len(batch)
        if n == 1:
            out.append(batch[0].copy())
            continue
        if n <= 3:
            cols, rows = n, 1
        elif n == 4:
            cols, rows = 2, 2
        elif n == 5:
            cols, rows = 5, 1
        elif n <= 6:
            cols, rows = 3, 2
        else:
            cols, rows = 3, math.ceil(n / 3)

        resized: list[Image.Image] = []
        for im in batch:
            rgb = im.convert("RGB")
            sc = min(1.0, float(cell_max_h) / max(1, rgb.height))
            nw = max(1, int(round(rgb.width * sc)))
            nh = max(1, int(round(rgb.height * sc)))
            resized.append(rgb.resize((nw, nh), Image.Resampling.LANCZOS))

        cw = max(im.width for im in resized)
        ch = max(im.height for im in resized)
        pad = 6
        canvas = Image.new("RGB", (cols * cw + (cols - 1) * pad, rows * ch + (rows - 1) * pad), (24, 24, 28))
        for idx, im in enumerate(resized):
            r, c = divmod(idx, cols)
            x = c * (cw + pad) + (cw - im.width) // 2
            y = r * (ch + pad) + (ch - im.height) // 2
            canvas.paste(im, (x, y))
        out.append(canvas)
    return out


def decision_pick_images(
    client: DecisionClient,
    frames: list[Image.Image | str | Path],
    criteria: str,
    *,
    max_images: int | None = None,
    threshold: float = 0.55,
    collage: bool = True,
    resolution: str = "low",
    model: str = "gemini-decision-2",
    recorder: RunRecorder | None = None,
) -> dict[str, Any]:
    """Select key screenshots matching `criteria` on demand and optionally pack into <=3x3 collages."""
    if not frames:
        return {
            "api_ok": True,
            "api_calls": 0,
            "picked_indices": [],
            "picked_images": [],
            "collages": [],
            "scores": [],
            "input_tokens": 0,
            "cost_usd": 0.0,
        }

    t0 = time.perf_counter()
    pil_frames: list[Image.Image] = [
        f.convert("RGB") if isinstance(f, Image.Image) else Image.open(f).convert("RGB") for f in frames
    ]
    # Mathematically guaranteed to return [0] for a single frame (avoids pointless Decision-2 RTT)
    if len(pil_frames) == 1:
        return {
            "api_ok": True,
            "api_calls": 0,
            "picked_indices": [0],
            "picked_images": [pil_frames[0]],
            "collages": [],
            "scores": [1.0],
            "input_tokens": 0,
            "cost_usd": 0.0,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    def _score_one(pair: tuple[int, Image.Image]) -> tuple[int, float, dict[str, Any], float, bool]:
        idx, im = pair
        ct0 = time.perf_counter()
        payload = {
            "model": model,
            "input": [
                {"type": "text", "text": f"评估这张手机截图是否包含满足以下要求的关键信息：{criteria}"},
                img_part(im, resolution),
            ],
            "questions": {
                "keep": {
                    "type": "noul",
                    "instructions": f"这张截图是否包含对「{criteria}」有重要价值的清晰信息（非空白、非纯过渡、非无用凑字）？",
                }
            },
        }
        res = client.create_decision(payload)
        cms = (time.perf_counter() - ct0) * 1000.0
        ok = bool(res.get("api_ok"))
        ans = (res.get("response") or {}).get("answers") or {} if ok else {}
        s, _ = _parse_noul(ans, "keep")
        return idx, (round(float(s), 4) if s is not None else 0.0), res, cms, ok

    scores_map: dict[int, float] = {}
    tot_tok = 0
    tot_cost = 0.0
    all_ok = True
    any_ok = False
    with ThreadPoolExecutor(max_workers=min(4, len(pil_frames))) as ex:
        results = list(ex.map(_score_one, list(enumerate(pil_frames))))
    # Record usage on the main thread so thread-local RunRecorder parent span stays accurate!
    for idx, sc, res, cms, ok in results:
        tok, cost = _record_usage(recorder, model, res, cms)
        scores_map[idx] = sc
        tot_tok += tok
        tot_cost += cost
        all_ok = all_ok and ok
        any_ok = any_ok or ok

    ranked = sorted(range(len(pil_frames)), key=lambda i: scores_map[i], reverse=True)
    picked_idx = [i for i in ranked if scores_map[i] >= threshold]
    if not picked_idx and ranked and any_ok:
        picked_idx = [ranked[0]]
    if max_images is not None and max_images > 0:
        picked_idx = picked_idx[: int(max_images)]
    picked_idx.sort()

    picked_imgs = [pil_frames[i] for i in picked_idx]
    collages = _pack_collages(picked_imgs, max_per_grid=9) if (collage and len(picked_imgs) > 1) else []

    return {
        "api_ok": all_ok,
        "api_calls": len(pil_frames),
        "picked_indices": picked_idx,
        "picked_images": picked_imgs,
        "collages": collages,
        "scores": [scores_map[i] for i in range(len(pil_frames))],
        "input_tokens": tot_tok,
        "cost_usd": round(tot_cost, 6),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def decision_ask(
    client: DecisionClient,
    question: str,
    *,
    frame: Image.Image | str | Path | None = None,
    text_context: str | None = None,
    threshold: float = 0.60,
    resolution: str = "low",
    model: str = "gemini-decision-2",
    check_popup: bool = False,
    popup_threshold: float = POPUP_GUARD_DEFAULT_THRESHOLD,
    extra_questions: dict[str, dict[str, Any]] | None = None,
    auto_escalate_medium: bool = True,
    recorder: RunRecorder | None = None,
) -> tuple[bool, float, dict[str, Any]]:
    """Explicit single binary yes/no decision query over optional frame and/or text context.

    When `check_popup=True` and `frame` is provided, hitchhikes zero-extra-RTT `popup_present`
    and `popup_kind` questions (and optional `extra_questions`) on the same Decision call.
    """
    inp: list[dict[str, Any]] = []
    if text_context:
        inp.append({"type": "text", "text": str(text_context)})
    else:
        inp.append({"type": "text", "text": "请根据提供的手机屏幕画面或文本上下文准确作答。"})
    if frame is not None:
        im = frame.convert("RGB") if isinstance(frame, Image.Image) else Image.open(frame).convert("RGB")
        inp.append(img_part(im, resolution))

    q_spec: dict[str, Any] = {"ans": {"type": "noul", "instructions": question}}
    if check_popup and frame is not None:
        q_spec["popup_present"] = POPUP_GUARD_QUESTIONS["popup_present"]
        q_spec["popup_kind"] = POPUP_GUARD_QUESTIONS["popup_kind"]
    if extra_questions:
        for eq_id, eq_spec in extra_questions.items():
            if eq_id not in q_spec and isinstance(eq_spec, dict):
                q_spec[eq_id] = eq_spec

    t0 = time.perf_counter()
    res = client.create_decision(
        {
            "model": model,
            "input": inp,
            "questions": q_spec,
        }
    )
    ms = (time.perf_counter() - t0) * 1000.0
    tok, cost = _record_usage(recorder, model, res, ms)
    ok = bool(res.get("api_ok"))
    ans = (res.get("response") or {}).get("answers") or {} if ok else {}
    s, _ = _parse_noul(ans, "ans")
    sf = round(float(s), 4) if s is not None else 0.0

    popup_info: dict[str, Any] = {"present": False, "score": 0.0, "kind": "none"}
    if check_popup and frame is not None and ok:
        ps, _ = _parse_noul(ans, "popup_present")
        pk, _ = _parse_choice(ans, "popup_kind", {"none", "ad_or_noise", "valuable_benefit", "auth_or_risk"})
        psf = float(ps) if ps is not None else 0.0
        popup_info = {
            "present": bool(psf >= float(popup_threshold) and pk and pk != "none"),
            "score": round(psf, 4),
            "kind": str(pk or "none"),
        }

    extra_answers: dict[str, Any] = {}
    if extra_questions and ok:
        for eq_id, eq_spec in extra_questions.items():
            qtype = str(eq_spec.get("type") or "noul")
            if qtype == "choice":
                ck, cconf = _parse_choice(ans, eq_id, set((eq_spec.get("criteria") or {}).keys()))
                extra_answers[eq_id] = {"choice": ck, "confidence": cconf}
            else:
                nv, nconf = _parse_noul(ans, eq_id)
                extra_answers[eq_id] = {
                    "score": round(float(nv), 4) if nv is not None else None,
                    "confidence": round(float(nconf), 4) if nconf is not None else None,
                }

    # Gray-zone auto-escalation: when low-res vision returns an uncertain score (0.25..0.65) and no popup
    # already triggered, re-verify once at medium resolution to catch faint small icons/arrows.
    if (
        auto_escalate_medium
        and ok
        and frame is not None
        and resolution == "low"
        and not popup_info.get("present")
        and 0.25 <= sf <= 0.65
    ):
        yes2, sf2, meta2 = decision_ask(
            client,
            question,
            frame=frame,
            text_context=text_context,
            threshold=threshold,
            resolution="medium",
            model=model,
            check_popup=check_popup,
            popup_threshold=popup_threshold,
            extra_questions=extra_questions,
            auto_escalate_medium=False,
            recorder=recorder,
        )
        meta2["escalated_from_low"] = True
        meta2["low_score"] = sf
        meta2["api_calls"] = int(meta2.get("api_calls") or 1) + 1
        meta2["input_tokens"] = int(meta2.get("input_tokens") or 0) + tok
        meta2["cost_usd"] = round(float(meta2.get("cost_usd") or 0.0) + cost, 6)
        meta2["elapsed_ms"] = round(float(meta2.get("elapsed_ms") or 0.0) + ms, 1)
        return yes2, sf2, meta2

    return bool(ok and sf >= threshold), sf, {
        "api_ok": ok,
        "api_calls": 1,
        "score": sf,
        "popup": popup_info,
        "extra_answers": extra_answers,
        "input_tokens": tok,
        "cost_usd": round(cost, 6),
        "elapsed_ms": round(ms, 1),
    }


def decision_choose(
    client: DecisionClient,
    question: str,
    choices: list[str] | dict[str, str],
    *,
    frame: Image.Image | str | Path | None = None,
    text_context: str | None = None,
    resolution: str = "low",
    model: str = "gemini-decision-2",
    recorder: RunRecorder | None = None,
) -> tuple[str | None, float, dict[str, Any]]:
    """Explicit multi-choice (2..255 options) decision query."""
    if isinstance(choices, dict):
        criteria = {str(k): str(v) for k, v in choices.items()}
        key_to_out = {str(k): str(k) for k in choices.keys()}
    else:
        criteria = {f"c{i}": str(v) for i, v in enumerate(choices)}
        key_to_out = {f"c{i}": str(v) for i, v in enumerate(choices)}

    inp: list[dict[str, Any]] = []
    if text_context:
        inp.append({"type": "text", "text": str(text_context)})
    else:
        inp.append({"type": "text", "text": "请根据画面或文本上下文在给定选项中选择最准确的一项。"})
    if frame is not None:
        im = frame.convert("RGB") if isinstance(frame, Image.Image) else Image.open(frame).convert("RGB")
        inp.append(img_part(im, resolution))

    t0 = time.perf_counter()
    res = client.create_decision(
        {
            "model": model,
            "input": inp,
            "questions": {"pick": {"type": "choice", "instructions": question, "criteria": criteria}},
        }
    )
    ms = (time.perf_counter() - t0) * 1000.0
    tok, cost = _record_usage(recorder, model, res, ms)
    ok = bool(res.get("api_ok"))
    ans = (res.get("response") or {}).get("answers") or {} if ok else {}
    ck, conf = _parse_choice(ans, "pick", set(criteria.keys()))
    picked = key_to_out.get(ck) if ck is not None else None
    cf = round(float(conf), 4) if conf is not None else 0.0
    return picked, cf, {
        "api_ok": ok,
        "api_calls": 1,
        "choice": picked,
        "confidence": cf,
        "input_tokens": tok,
        "cost_usd": round(cost, 6),
        "elapsed_ms": round(ms, 1),
    }


def distill(
    client: DecisionClient,
    inputs: list[Any] | Image.Image | str | Path,
    topic: str,
    *,
    max_images: int | None = 3,
    pick_images: bool = False,
    collage: bool = True,
    model: str = "gemini-decision-2",
    ocr_runner: OcrRunner | None = None,
    recorder: RunRecorder | None = None,
    allow_path_strings: bool = True,
) -> dict[str, Any]:
    """Transparent polymorphic distillation: accepts images/paths, plain strings, or mixed lists.

    - Images -> `ocr_text` + `decision_filter` (useful original paragraphs); optional `decision_pick_images`
      only when `pick_images=True` (defaults to False to avoid wasted image-scoring RTTs).
    - Strings -> `decision_filter` directly (zero OCR overhead)
    """
    seq = inputs if isinstance(inputs, list) else [inputs]
    img_items: list[Image.Image | str | Path] = []
    str_items: list[str] = []
    for x in seq:
        if isinstance(x, Image.Image) or isinstance(x, Path):
            img_items.append(x)
        elif isinstance(x, str):
            if allow_path_strings:
                p = Path(x)
                if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") and p.is_file():
                    img_items.append(p)
                    continue
            if x.strip():
                str_items.append(x.strip())
        elif isinstance(x, ExtractedItem):
            str_items.append(x.text)
        elif isinstance(x, dict) and isinstance(x.get("text"), str):
            if x["text"].strip():
                str_items.append(x["text"].strip())
        elif x is not None:
            str_items.append(str(x))

    paragraphs = list(str_items)
    if img_items:
        paragraphs.extend(ocr_text(img_items, ocr_runner=ocr_runner, dedup_lines=True))

    useful_paras, filter_meta = decision_filter(
        client,
        paragraphs,
        f"保留与「{topic}」直接相关的核心事实与关键状态/警示说明原文，剔除导航按钮、免责声明、纯营销凑字与无关杂讯",
        model=model,
        recorder=recorder,
    )
    img_pick = (
        decision_pick_images(
            client,
            img_items,
            criteria=topic,
            max_images=max_images,
            collage=collage,
            model=model,
            recorder=recorder,
        )
        if (img_items and pick_images)
        else {"picked_indices": [], "picked_images": [], "collages": [], "cost_usd": 0.0}
    )
    api_ok_all = bool(filter_meta.get("api_ok", True)) and bool(img_pick.get("api_ok", True))
    total_calls = int(filter_meta.get("api_calls", 0)) + int(img_pick.get("api_calls", 0))
    total_tokens = int(filter_meta.get("input_tokens", 0)) + int(img_pick.get("input_tokens", 0))
    total_cost = round(float(filter_meta.get("cost_usd", 0.0)) + float(img_pick.get("cost_usd", 0.0)), 6)
    return {
        "api_ok": api_ok_all,
        "topic": topic,
        "useful_paragraphs": useful_paras,
        "raw_paragraph_count": len(paragraphs),
        "kept_paragraph_count": len(useful_paras),
        "picked_image_indices": img_pick["picked_indices"],
        "picked_images": img_pick["picked_images"],
        "collages": img_pick["collages"],
        "meta": {
            "api_ok": api_ok_all,
            "api_calls": total_calls,
            "input_tokens": total_tokens,
            "cost_usd": total_cost,
            "filter": filter_meta,
            "image_pick_cost_usd": img_pick.get("cost_usd", 0.0),
        },
    }
