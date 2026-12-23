# 02 · System Architecture & Atomic Primitives Deep Dive

> **Language**: **English** | [简体中文](../zh-CN/02-architecture-and-primitives.md)

Toco rests on a straightforward engineering thesis: **do not hard-code complex workflows into brittle, monolithic tools; instead, polish a small set of orthogonal, ergonomic, predictable atomic primitives so the model can compose them as naturally as ordinary Python.**

This note breaks down the five core architectural components of Toco v5.3: the isolated Python sandbox, the 4 orthogonal primitive groups, zero-friction piggyback guardrails, Directory Roadbooks, and Glass-Box Macros (plus Small–Large Model Supervision and our single-source-of-truth prompt layout).

---

## I. Sandboxed Python Execution: Safe, Stateless, Checkpoint-Preserving

With a single tool call—`run_script(code, summary, profile="full"|"operator")`—the LLM dispatches an entire multi-step workflow to the execution sandbox:

- **0ms AST Static Gate + Isolated Child-Process Pipe RPC**: Scripts run in a dedicated child process with `os`, `sys`, `subprocess`, `open`, networking, and `eval` physically unavailable. All device touches, screenshots, OCR calls, and decision requests cross a controlled pipe RPC to the host process. Standard libraries `re`, `json`, `math`, `datetime`, `statistics`, and `collections` are pre-injected (`profile="full"` additionally exposes `PIL` and `numpy`).
- **Streaming Persistence, Zero Lost Work**: Inside any loop, calling `emit(record)` appends structured records directly to the output buffer as soon as they are collected. Even if a run hits a step-budget pause (`budget_paused`) or safety stop (`escalated`), every `emit()` record, captured `stdout`, and in-progress long screenshot captured up to that exact line is returned intact.
- **Fail-Fast Handback to the Exact Line**: Bare `except:` clauses are blocked from swallowing halt signals. Any grounding miss, failed precondition, drift-guard interception, or safety-redline trigger stops immediately, returning the **exact failing Python line number and source line** alongside a fresh high-res frame for the main model to take over.
- **Tiered Profile Isolation**:
  - `profile="full"` (L3 Main Commander): Permitted to pass `[0..1000]` normalized coordinates derived from previously viewed screenshots or runtime `item.xy`; default budget is 100 steps (adjustable as needed).
  - `profile="operator"` (L2 lightweight subagent, hard-locked server-side): Enforces dual AST + runtime blocking on handwritten coordinates inside scripts (forcing OCR / decision grounding), with a 10-step budget cap that gracefully pauses and generates an incremental audit collage.

---

## II. Four Orthogonal Atomic Primitive Groups (Pre-Injected, Zero `import`)

The entire sandbox surface consists of 4 tightly scoped primitive groups covering everything from physical touch to structured information distillation:

### 1. Touch Primitives (Grounding Decoupled from Gestures)
- `tap(exact_text=None, intent=None, xy=None, require=None, count=1, wait="navigate")`
  - **Transparent Tiered Grounding Route**: Passing `exact_text` tries **zero-cost local OCR** first (automatically handling 1–2 char spurious prefixes caused by dark leading icons). If OCR misses or hits duplicate text on screen—and `intent` is also supplied—it falls back seamlessly to the lightweight vision decision model without the script ever needing `try/except`.
  - **`count=N` Single-Ground Burst Tapping**: Natively handles repeated taps such as deleting N characters (`tap(⌫, count=3)`), double-tapping, or incrementing quantities—eliminating any need for a separate `double_tap` primitive.
  - **`require=` Pre-Tap Hard Precondition**: Verifies expected screen state before firing; if unmet, halts cleanly with zero mis-taps.
- `long_press(...)` / `swipe(direction, speed="normal"|"fast"|"slow_stitch")` / `drag(start, end)` / `pinch(action="zoom_in"|"zoom_out")`
  - `swipe()` returns a `SwipeResult` object with a `.changed` boolean (`if not swipe("up"): break` gives zero-cost bottom-of-list detection).
- `type_text(text, xy=None, exact_text=None, intent=None)`
  - **Strictly touch-only text entry**: Writes text to the clipboard over LAN, then taps the centered clipboard suggestion chip above the soft keyboard. Natively supports CJK, emoji, multiline text, and URLs—never implicitly clears existing fields and never injects a synthetic hardware Enter key—staying 100% isomorphic with the Zero-ADB External USB Touchscreen.
- `press_key(name)`: Restricted to physical/system navigation keys (`BACK / HOME / RECENT / VOLUME_UP / VOLUME_DOWN`); `BACK` and `HOME` include lightweight fast-settle synchronization so the next action never fires mid-transition.

### 2. Screen Inspection & Flow Control
- `see(condition=None, exact_text=None) -> bool`: Text checks route through zero-cost OCR; semantic visual checks route through the lightweight decision model (automatically escalating gray-zone scores to higher resolution). **Strict contract purity**: the runtime never silently rewrites the model's predicate.
- `assert_see(...)` / `wait_until(..., max_s=8.0)`: Hard assertions and polling waits that halt and hand back control immediately on failure or timeout.
- `escalate(reason)`: Allows the model's own script logic to trigger an immediate stop and hand a fresh frame back to the main brain whenever it detects an unexpected branch.

### 3. Explicit Camera & Lossless Long Screenshots
- `snapshot(tag="snap") -> FrameHandle`: The model decides which key frames deserve to be kept; frames register automatically under `data.snapshots[tag]` for on-demand `read_file` inspection—eliminating the noise of "one screenshot per tap."
- `with longshot(name="detail") as shot:`: Ergonomic context manager for tall scrollable pages. Automatically captures frame 0 on entry, records frames on each `swipe("up", speed="slow_stitch")`, and stitches a lossless vertical panorama on exit via a pure-NumPy 8-strip algorithm while preserving the raw `shot.frames` slice list.
  - **Subtle Engineering Detail**: Passing `shot` directly to `ocr_text(shot)` or `distill(shot, topic)` automatically runs OCR slice-by-slice across the original frames and deduplicates only across page boundaries—preventing tall stitched images from tripping OCR detector downscale limits.

### 4. Offline Compute & Decision Primitives (Keeping Acquisition & Filtering Inside the Sandbox)
These primitives are the workhorses behind our 75%–94% main-model image reduction:

- **`ocr_text(images) -> list[str]`**: Zero-cost local OCR (pluggable Apple Vision / RapidOCR hybrid backend) that avoids false intra-frame deduplication, deduplicates cleanly across scroll seams, and flags low-confidence spans with `[low_conf]`.
- **`extract_items(frame=None, dedup=None, skip_bottom_clipped=True) -> list[ItemProxy]`**: **Universal card extraction**. On multi-item pages—e-commerce waterfall feeds, social feeds, comment threads, and system settings—raw OCR yields dozens of disconnected text fragments. That sparked a direct idea: **what if we had one app-agnostic primitive that clusters every card's title, badges, and price into structured items with ready-to-tap coordinates?** We combined zero-cost local OCR boxes + the raw frame → concurrent binary decisions from the lightweight decision model for card membership and adjacency edges → Union-Find clustering, then derived each card's bounding box and tap coordinate `item.xy` (bound to its source frame ID to prevent stale taps after scrolling). Paired with `ItemDeduper` for cross-scroll deduplication, one interface cleanly covers two-column waterfall grids, single-column feeds, comment lists, and settings screens.
- **`decision_filter(items, criteria) -> list`**: 1-shot text-only decision batch filter over arbitrary lists (up to 80 items per batch, preserving original types and ordering while tolerating occasional OCR typos)—condensing dozens of noisy candidates into the exact target subset in ~1 second.
- **`decision_ask(question, frame=None, text_context=None)` / `decision_choose(question, choices, ...)`**: Mid-script binary or multiple-choice queries to the decision model (e.g., verifying whether a calculator is in `DEG` or `RAD` mode).
- **`decision_pick_images(frames, criteria)` & `distill(inputs, topic, pick_images=False)`**:
  - `distill` accepts screenshots, `longshot` handles, or plain text lists: runs zero-cost local OCR first, then uses the decision model to strip disclaimers, filler promos, and UI chrome—keeping only verbatim passages relevant to `topic`.
  - `decision_pick_images` scans a slice sequence in parallel, picks only frames containing key charts or photographic evidence, and auto-packs them into a collage registered under `snapshots`.
  - **Empirical Collage Density Findings (6-Panel / 9-Panel / 12-Panel Ceiling)**: We explicitly tested multimodal readability boundaries on real-device collages: **6-panel grids** keep even small body text crisp; **9-panel grids (3×3)** hit the sweet spot between image savings and everyday legibility; **12 panels** is roughly the legibility ceiling before fine detail degrades. The runtime therefore defaults to packing at most **3×3 (9 panels)** per collage (splitting overflow across additional collages) and switches to 6-panel or single full-res frames when inspecting fine print.

---

## III. Zero-Friction Piggyback Guardrails

A distinctive physical property of the 0-Token Lightweight Decision Model is **image-encoding amortization**: **piggybacking 2–3 extra yes/no questions onto the same frame in a single request reuses the image encoding completely, adds negligible latency, costs under `$0.00004` per step, and perturbs primary grounding scores by just `Δ=0.0009`.**

Riding that "free piggyback," Toco turns 4 global protections into always-on default guardrails (no outer `with` boilerplate required unless overriding policy or adding custom watchers via `with guard(watch=...)`):

1. **Ad / Review / Update Popups (`popup_ad="close"`)**: When a floating ad modal obscures primary content and exposes a dismiss button, closes it automatically and retries the interrupted line in place.
2. **Broken Loads / Network Errors (`error_page="retry"`)**: Retries once automatically, escalating to the main model if the error persists.
3. **Real Promotions / High-Stakes Choice Modals (`popup_benefit="escalate"`)**: Never makes substantive decisions on the user's behalf—halts immediately and hands back control.
4. **Safety Redlines (`safety`, non-downgradeable hard stop)**: Any login screen, SMS verification code, CAPTCHA, or payment confirmation triggers an immediate pure-vision halt and handback (in ADB mode, optionally reinforced by a zero-token `foreground_app()` check catching transitions to sensitive auth activities).

Combined with the **17ms Pre-Tap Local Drift Guard** (see [Experiment 04](experiments/04-pre-tap-roi-and-long-horizon.md)), these form a safety floor that stays invisible during normal execution and brakes in milliseconds when reality diverges.

---

## IV. Directory Roadbooks: Orchestrate Without Seeing Screenshots

Many agents store experience as flat RAG chunks—or dump every button of an app into a multi-thousand-word monolith that bloats uncontrollably over time.

We went back to first principles on a roadbook's **true job**: **a roadbook is not a post-hoc dictionary; it exists so the model can read it before entering an app—without viewing a single screenshot—and immediately write a high-quality multi-step orchestration script.**

Toco organizes each frequently used app into a three-part directory (rarely used apps need no upfront mapping and accrue lightweight experience automatically at zero cost from past traces):

```text
knowledge_base/apps/<app_slug>/
├── index.md          # Cognitive map (compact, always read first): User tips (top priority) + app structure + abstract page map + global pitfalls
├── pages/            # Execution specs (loaded on demand): Exact control labels, 3-part intents, wait tiers, stop anchors
│   ├── home.md
│   └── detail.md
└── macros.py         # App-specific Glass-Box Macros (single source of truth on disk)
```

- **Decoupled Cognitive vs. Execution Layers + User Tips Pinned at Top**: `index.md` avoids listing brittle button labels; instead it explains how the app is structured (bottom tabs and what each owns) while placing **the user's own habits and domain tips at the highest priority**—for example, practical shopping rules accumulated over time (such as "in a shopping-deals community, default relevance sorting often surfaces better prices than newest-first," or "when buying daily essentials, filter for official flagship stores and avoid specific additives in the ingredient table"). Saved once via `add_user_tip`, those preferences automatically govern every future session in that app, while granular button specs live in `pages/*.md` and load only when needed.
- **Zero-Vector-DB Hybrid Retrieval (`query_roadbook`)**: Even for massive multi-dozen-screen apps like System Settings, Toco avoids heavyweight vector databases or tokenizers—coarse ranking runs pure-Python field-weighted **BM25 + CJK 2-grams** (`0–3ms, $0`), followed by semantic reranking via the decision model, returning the top pages' breadcrumb parent chain, bodies, and matching macro source code in a single call.

---

## V. Glass-Box Macros: Three Wins from One Simple Idea

Every app's `macros.py`—alongside device-level `device_macros.py` (such as `macros.open_app` and `macros.back_until`)—is **silently mounted into the sandbox globals at startup with no `import` required and zero pollution of the main model's idle context**. An app's macros surface only when the model queries that app's roadbook.

Crucially, rather than exposing macros as opaque "black-box tools" with signatures alone, `query_roadbook` uses Python AST to **unbox and display the actual macro source code directly to the model**. In real-device runs, this pays off in three concrete ways:

1. **Living Few-Shot Examples**: Reading 15 lines of clean, real macro code immediately shows the model how `see()`, `tap(exact_text, intent)`, `wait` tiers, and occlusion checks fit together—far more effectively than hundreds of words of abstract rules in a system prompt.
2. **Inline Editing Instead of Blind Black-Box Calls**: Whenever a task deviates slightly from a macro's default path (e.g., a flow is already halfway open, or the final submit step should be skipped), the model sees exactly what each line does and adapts just the lines it needs—ending the "black-box macro failed and now I'm flying blind" failure mode.
3. **One-Line Invocation to Save Output Tokens**: When a macro matches the need verbatim (launching an app, safely backing out to a home screen, running a standard search), the model verifies the source in a glance and calls `macros.open_app(...)` in one line—fast and token-light.

---

## VI. L3 ↔ L2 Small–Large Model Supervision (Token-Light Inspection · Mid-Flight Takeover · Seamless Handback)

Small models are cheap and fast over short sequences, yet inevitably have occasional lapses during long real-device tasks. To **capture small-model cost savings without trading away task completion**, Toco centers its Small–Large Model Supervision on **zero disturbance when healthy, ultra-low-token visual inspection, and seamless mid-flight takeover with handback to the exact same small-model context** (see [03 · Design Philosophy](03-design-philosophy-and-emergence.md) for the rationale):

- **Dual Supervision Modes & Three-Way Hot Switch (`subtask_control`)**:
  - `supervision="autonomous"` (default for read-only lookups and exploration): Relaxes periodic check-ins to every 25 steps, relying on the background 0-Token watchdog + piggyback safety sentinels so the main model stays uninterrupted and receives only a concise summary plus 1–3 key evidence frames at the end.
  - `supervision="strict"` (high-risk write flows): Pauses every 9 steps and compiles **1 uncluttered 6/9-panel incremental trajectory collage** (marked only with minimal red dots and swipe arrows; individual full-res frames are opened only if a cell is unclear).
  - **Seamless Three-Way Hot Switch**: On any pause, the backend locks device writes immediately. After glancing at the collage, the main model chooses: (1) `resume` to wake the exact same small model in place; (2) `takeover` (automatically receiving the latest full-res screenshot) to resolve a tricky 1–2 step bottleneck manually, then `resume(handover_note=...)` to hand control straight back to the same small-model context; or (3) `finish` to wrap up and deliver.
- **Targeted Guardrails Instead of Blanket Handcuffs**: Backed by a 170-question head-to-head benchmark showing next-gen small models like `gemini-3.5-flash-lite` match frontier models when predicting normalized coordinates directly on viewed images with automatic `crop_zoom` mapping (`100%` on 12 ultra-dense targets, `92.2%` on real apps), we **fully unlocked direct `[0..1000]` coordinate reporting for small models on viewed screenshots**. Server-side guardrails focus strictly on what actually prevents drift: 10-step `profile="operator"` auto-`budget_paused`, blocking heavy vision libraries, and an exclusive `supervisor_token` preventing subagents from unlocking themselves or altering roadbooks.
- **0-Token Watchdog + Out-of-Process 100× Briefing Compressor**: Silently catches frozen repeated taps, multi-step visual loops, and consecutive failures; when the parent model needs a deeper audit of an L2 run, `inspect_subagent_brief` strips private chain-of-thought out-of-process and compresses 100k+ token logs by **`33×–289×`** into a crisp multi-hundred-word objective brief in `3–10ms`.

*(Note: In later real-device evaluations, once `L3 + run_script + Decision` became so ergonomic, routine tasks often ran both faster and cheaper directly under L3 scripting—causing L2 to settle naturally into its highest-leverage niche: context-isolated read-only exploration and roadbook drafting on unfamiliar complex apps. See [Real-Device System-Level Pitfalls](field-notes/real-device-pitfalls.md).)*

---

## VII. Three-Layer Zero-Duplication Prompt Architecture (Single Source of Truth)

Early on we hit a classic maintenance trap: repeating tool instructions across `SKILL.md`, agent system prompts, and MCP tool schemas wasted tokens and drifted out of sync on every code change. We consolidated into three strictly non-overlapping layers:

1. **`SKILL.md` (Shared Mental Model & Playbook)**: Captures only architectural layering, decision-model capability boundaries, the three-part `intent` template, pure-touch rules, and roadbook conventions—zero duplicated parameter signatures.
2. **Agent System Prompts (Role Boundaries & Redlines)**: Provides only a compact bird's-eye overview of the 4 primitive groups and safety rules. The main agent always reads `SKILL.md` on turn 1 and `run_script.json` before scripting—**"sharpening the axe saves time chopping wood"**; we never hide the playbook just to shave a single tool call.
3. **MCP Tool Schema (`run_script.json`, Sole API Dictionary)**: Every exact parameter signature, return-object attribute, and sandbox constraint lives here, auto-generated alongside the code so it never drifts.
