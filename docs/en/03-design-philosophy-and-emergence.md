# 03 · Design Philosophy, Weak-Model Litmus Testing, and Emergent Orchestration

> **Language**: **English** | [简体中文](../zh-CN/03-design-philosophy-and-emergence.md)

Building the architecture and primitives is only half the story. What truly sets the ceiling of an agent system is rarely lines of code—it is a small set of **engineering principles** forged through repeated real-device testing.

This note lays out the 5 core ideas distilled during Toco's evolution, followed by three real-device orchestration episodes that genuinely surprised us.

---

## Principle 1: Nail Near-Zero-Blindspot Grounding First, Then Engineer Cost Down

In real-device mobile automation, `90%–94%` single-step tap accuracy looks impressive on paper, yet collapses on any 50+ step task: **`94%` accuracy means one mis-tap every 16 steps**. Inside a real app, a single mis-tap can launch an ad, dismiss an unsaved form, or trigger an unwanted deletion.

Grounding and perception are the foundation every higher-level workflow stands on. When we pushed Toco forward intensively in December 2026, we locked in a strict engineering sequence:

> **Never settle for "probably taps right." First, under a zero-output-token, zero-CoT lightweight decision API, engineer a near-zero-blindspot, cross-vendor fallback grounding engine. Only after the floor is rock-solid do we layer zero-cost local OCR, raw-image direct prediction, and the 17ms drift guard on top to drive cost and latency down.**

That thread runs through the entire vision stack: we first pushed weak raw-image decision models to **`100%` blind-test firing precision (`166/166` zero mis-taps, `98.92%` overall accuracy)** via progressive expanding zoom + anti-vote-split soft centroids. With the floor secured, we placed zero-cost local OCR in slot 1 to absorb the vast majority of text controls and let raw-image `50×50` (`~$0.0002`) carry high-frequency visual grounding. **The fallback floor determines whether the system works at all; the harness determines how far and how cheaply it scales. Never reverse that order.**

---

## Principle 2: Ride Next-Gen Model Capabilities—Don't Carry Legacy Assumptions

The easiest mistake in agent harness design is treating defensive patches written for yesterday's models as eternal laws, accidentally handcuffing tomorrow's stronger models. Twice during Toco's iteration we deliberately overturned our own defensive assumptions based on fresh data:

1. **Unlocked Direct Coordinate Reporting for Small Models Once Benchmarks Matched Frontier Models**:
   - Early on, assuming lightweight models (like `Flash-Lite`) had noisy coordinate accuracy, we hard-blocked handwritten `xy` coordinates for L2 subagents in both the sandbox and MCP backend.
   - Yet in real-device long-horizon tasks and public evaluations, we observed that next-gen `gemini-3.5-flash-lite` paired with `crop_zoom` local magnification rarely needed external grounding help. We immediately ran a head-to-head benchmark across **12 ultra-dense small controls + a 158-item v2 real-app suite**: `gemini-3.5-flash-lite` scored **`12/12 (100%, 7.2/1000)`** raw-image direct accuracy and **`92.2%`** on valid real-app responses—beating every 4B offline dedicated grounding model we tested. We **immediately lifted the ban on small models reporting direct `[0..1000]` coordinates on viewed screenshots**, tightening guardrails onto what actually prevents drift: step budgets, loop watchdogs, and 6/9-panel grid inspections.
2. **Demoted Detectors & Dual-Image SoM to Pluggable Fallbacks Once Raw-Image Decision Models Hit 100%**:
   - Our progressive expanding zoom (`98.92%`) and slot-aligned 7-color solid-fill dual-image SoM (which achieved `28/28 = 100%` on OpenAI `/v1/decisions`) remain hugely valuable for cross-vendor portability and first-gen decision models. Yet the moment second-gen `gemini-decision-2` scored **`12/12 + 28/28 (100%)`** on raw-image `50×50` with zero detector and zero overlay drawing, we showed zero attachment—making raw-image `50×50` the default fast path and keeping dual-image SoM and progressive zoom as pluggable engines for cross-vendor or weaker raw-image models.

This crystallized into Toco's defining engineering rule:

> **Every layer of framework complexity and restriction must continually re-earn its keep against the empirically measured capabilities of current models.**

Good harness engineering **unleashes what strong and weak models already do natively, while using minimal guardrails to cover what models physically cannot do** (zero-cost local compute, 17ms pre-tap animation drift checks, crash-safe checkpointing, loop interruption)—never building thick state machines just to make the framework look clever. That is also how we executed multiple major refactors in spare-time sprints across December: build automated regression suites and black-box trace auditing first, then ruthlessly delete any complex mechanism the same day new model data renders it obsolete.

---

## Principle 3: Small–Large Model Supervision + Using Legacy Weak Models as an API Ergonomics Litmus Test

Instead of forcing strong and weak models into one mold, we assign responsibilities by measured capability: the L3 Main Commander gets full scripting autonomy (no artificial line-count caps, no rigid "don't look at screenshots" bans—just crystal-clear documentation of tool capabilities and cost boundaries), while lightweight small models handle cheap short bursts and isolated exploration.

### The Core Challenge of Small–Large Model Supervision: Token-Light Oversight, Instant Takeover, and Seamless Handback

In real-device runs, small models (such as `Flash-Lite`) dramatically cut cost and run fast and reliably over short sequences (with direct coordinate output and automatic `crop_zoom` mapping enabled). Yet give them too much unsupervised runway and **unpredictable lapses inevitably creep in**—hammering an unresponsive button, ping-ponging between two screens, getting tripped up by a counterintuitive popup, or drifting off-track down an unfamiliar branch.

That creates a classic dilemma: if the frontier model inspects every step, cost savings evaporate; if the small model runs totally unchecked, long-horizon success rate craters. Accordingly, **Toco's Small–Large Model Supervision focuses less on "how to decompose tasks" and instead nails three concrete engineering loops to cut cost while guaranteeing completion**:

1. **Zero Disturbance When Healthy; 0-Token Watchdog Catches Silly Loops**:
   - A background zero-extra-token anomaly watchdog silently intercepts frozen repeated taps, multi-step screen cycles, blind-scroll oscillations, and consecutive errors—never interrupting the main model while the small model is making clean progress.
   - Risk-tiered oversight pairs relaxed autonomous intervals for read-only lookup/exploration with strict periodic inspections for high-risk writes, backed by graceful 10-step `budget_paused` checkpoints rather than harsh "reject scripts over 15 lines" rewrite loops that pollute context.
2. **Ultra-Low-Token Inspection So the Main Model Sees the Whole Picture at a Glance**:
   - **One Incremental Collage Visually**: On pause or report, instead of dumping a dozen full-screen screenshots into the main model, Toco packs them into **1 uncluttered 6-panel or 9-panel trajectory collage** (annotated only with minimal red dots and swipe arrows—empirically, 6 panels preserve tiny text and 9 panels hit the efficiency sweet spot). For the cost of a single image, the main model audits 6–9 steps in one glance and opens a single full-res frame by index only when needed.
   - **100× Text Compression**: When deep trajectory auditing is required, an out-of-process briefing compressor physically strips verbose subagent reasoning and compresses 100k+ token logs by **`33×–289×`** into a few hundred words of objective summary in `3–10ms`.
3. **Seamless Mid-Flight Takeover and In-Place Handback**:
   - The moment an inspection pause or watchdog fires, the backend locks subagent writes (guarded by an exclusive supervisor token so the subagent cannot self-unlock). After scanning the collage, the main model executes a **three-way hot switch**:
     - **Healthy progress → Resume in place**: Wakes the exact same paused small model—zero cold start, zero re-briefing.
     - **Stuck / minor drift → Take over, unblock, and hand straight back**: Takeover automatically supplies the latest single full-res screenshot; the main model executes 1–2 surgical actions to clear the obstacle, attaches a short corrective `handover_note`, and returns control to the **same small-model context** so it finishes the remaining cheap steps from the fresh screen state.
     - **Nearly done or goal verified → Finish and deliver**.

The main model never has to babysit step-by-step, and minor hiccups never force throwing away an entire run—**letting cheap small models carry the bulk of execution while the frontier model intervenes surgically at minimal cost and hands right back.**

### A Surprisingly Powerful General Method: Running Legacy Weak Models as an API Ergonomics Litmus Test

While refining our Python sandbox primitives, we initially used free-tier legacy weak models just to test whether they could write short scripts. After three rounds of 15 spoiler-free real-context prompts, we stumbled onto a far more valuable general methodology:

> **Frontier models are too smart for your own good. Even if your API has awkward parameter ordering, ambiguous names, or missing half-sentences in the docs, a strong model will quietly reason around your mistakes and hide the design flaws. Running an older, weaker model cold against your tool docs turns it into a hyper-sensitive canary that exposes every unergonomic, unintuitive, or ambiguous corner immediately.**

Spending only `~40k` free tokens across 3 rounds of weak-model checkups handed us **8 instant API ergonomics upgrades** (five representative fixes):
1. `see(condition, exact_text=None)` previously required its first argument, forcing two weak models to fabricate dummy strings like `condition="text"` when checking text → immediately made both arguments optional and symmetric.
2. Weak models accessed `shot.image` inside the `with longshot() as shot:` block and crashed → immediately converted it to a lazy-stitching `@property` that works both inside and outside the block.
3. Weak models tried to scroll further down a detail page by calling `swipe("down")` → pinned explicit physical gesture direction on line 1 of the doc (`up` = finger drags upward to reveal content below).
4. Weak models mistook `macros.back_until` for scrolling back to the top of a page → explicitly stated in its signature docs that it presses the system `BACK` key.
5. Weak models forgot `emit()` (using `print()` instead) and forgot to wrap code in `with popup_guard:` → upgraded the sandbox to auto-capture `stdout` alongside results and promoted the piggyback guard to an **always-on default with zero indentation**.

Handing tools that even a weak model writes cleanly on the first try to a frontier model produces an immediate step-change in performance.

---

## Principle 4: Killing Working Prototypes—Why We Switched from Declarative FSMs to Sandboxed Python

Toco's current minimalist form exists because we were willing to delete early mechanisms that already worked end-to-end on real hardware, simply because they weren't clean enough:

1. **Retired our working declarative visual state machine (`op: "fsm"`)**: Our generic FSM already completed a 16-step fully autonomous extraction of product details and follow-up reviews on a major e-commerce app for just `$0.00286`. Yet inspecting that JSON payload revealed **70+ lines of deeply nested schemas** where the model had to manually track defensive state flags—painful to read and fragile to generate on the fly.
2. **Token Measurements Settled the Debate for Sandboxed Python**: To verify whether Python truly outperformed custom DSLs, we encoded the exact same uncommented multi-step scraping flow in 4 formats and counted tokens precisely:

| Orchestration Format | Equivalent Script Tokens | Delta vs. Python | Model Fluency & Readability |
| :--- | :---: | :---: | :--- |
| **Sandboxed Python Script** | **902 tok** | **Baseline** | Native pretraining fluency; natural loops, variables, functions & comments |
| Compact Single-Line JSON | 868 tok | `-3.8%` | Unreadable for humans and models alike; prone to bracket misalignment |
| YAML DSL | 1,134 tok | **`+25.7%`** | Forces bespoke dialects like `$var` / `break_if` |
| Pretty-Printed JSON | 1,497 tok | **`+66.0%`** | Bloated; burns output window rapidly |

The numbers spoke for themselves: **Sandboxed Python not only dominates in expressiveness, it uses 20% fewer tokens than YAML and 40% fewer tokens than pretty-printed JSON.**

---

## Principle 5: Provide Clean Atomic Primitives, Witness Emergent Orchestration

Once we stopped scripting rigid playbooks for the model and simply gave it 4 orthogonal primitive groups, Glass-Box Macros, and clear capability boundaries, three real-device runs produced spontaneous engineering patterns we never anticipated:

### Emergent Case 1: Google Calculator 52-Step Sequential Verification — Inventing a Keypad Coordinate Dict & Burst Helper
Asked to compute 3 complex scientific expressions and audit calculation history, the model had never been taught keypad mapping. It opened the calculator with a 4-line script, captured one screenshot, **read the key layout once**, and immediately authored a complete `KEYS = {'√': [130, 453], 'sin': [377, 519], ...}` normalized coordinate map plus a `def press_seq(seq):` helper in its next script—even throwing in `decision_ask()` to verify `DEG` angle mode in the corner. Across **52 real keystrokes, pure execution averaged just `1.39 s/step`**, while the main model inspected only 9 screenshots (**82.7% fewer images**).

### Emergent Case 2: Major E-Commerce App 34-Product Vitamin D Deep Research — Assembling a 6-Stage Data Pipeline from Scratch
During a 60.9-minute stress test requiring deep ingredient-table inspection and unit-price normalization across at least 30 distinct products, the model received zero scraping templates and autonomously built a textbook 6-stage pipeline inside the sandbox:
1. **Cross-batch memory + proactive query expansion**: Maintained `SEEN_PATTERNS` for `0ms` local deduplication and pivoted search keywords on batch 4 to broaden product coverage.
2. **Two-stage filtering funnel + in-batch caching**: Filtered out compound formulas and irrelevant categories locally at `$0` via a blacklist first, forwarding only clean candidates to `decision_filter` with result caching.
3. **Zero-cost detail-page cruising + bottom cutoff**: Scrolled 7 screens using pure `snapshot + ocr_text`, breaking immediately when OCR hit "Similar Recommendations / Also Viewed"—zero cloud decision calls inside product detail pages.
4. **Automatic keyframe tagging (`key_tags`)**: Registered snapshot tags strictly on slices matching ingredient/nutrition/approval keywords.
5. **Custom context-window line extractor (`extract_key_lines`)**: Pulled surrounding lines `i-1..i+2` around every keyword hit so table headers and numeric values persisted as intact pairs via `emit()`.
6. **Custom `fast_back_to_list()`**: Pressed `BACK` and checked list-page markers via local OCR first, falling back to `macros.back_until` only on a miss.

The full **626-step real-device run required only 36 images inspected by the main model (94.3% fewer images)**—producing an exact active-ingredient unit-price ranking and even catching a listing whose search-card bait specification contradicted its detail-page label.

### Emergent Case 3: Google Play 4-App Comparison — Self-Authored Navigation Helpers
When tasked with scrolling a listing, returning cleanly to the top, and visiting 4 distinct app detail pages in sequence, the model encapsulated `def scroll_to_top():` at the top of its script—using "fully visible and unobstructed by top/bottom bars" as its stop condition. All 6 scripts executed green on the first try (48 steps, only 13 images inspected).

> Together, these three runs validate Toco's core conviction: **stop treating frontier models like form-filling clerks; hand them clean, orthogonal, transparent atomic primitives, and the orchestration they write will routinely outshine what the framework author would have hard-coded.**
