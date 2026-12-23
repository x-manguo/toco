# Experiment 02 · Field Guide to 0-Token Decision Models: Counterintuitive Quirks, Micro-Ablations & Reasoning Ceilings

> **Language**: **English** | [简体中文](../../zh-CN/experiments/02-decision-model-insights.md)

> **Why study the "temperament" of Decision models specifically?**
> Toco delegates over `80%` of high-frequency visual grounding, state verification, popup sentinels, and list filtering to ultra-lightweight Decision models (no verbose chain-of-thought CoT, `0` output tokens, `~$0.0001` per call). Mechanistically, these models behave very differently from general-purpose LLMs—**tweaking a few words, adding one extra image, or drawing a single circle can swing accuracy by `20–50` percentage points.**

This field guide compiles the **`9` most illuminating controlled micro-ablations** we ran across two generations of Decision models. Every single finding translated directly into a hard rule in production code.

---

## 1. 5-Level Description Ablation (`A0–A4`): Why Macro Spatial Directions Backfire

When auditing the `18` toughest items in our 1,200-item grounding benchmark where all `4` strategies failed simultaneously, we found that **exactly half (`9/18`) were not perception failures at all—upstream had blindly copied Android's invisible `content-desc`** (e.g., the screen showed only a tiny calendar icon, yet the prompt asked for `"Jump to today"`).

We sampled `n=30` hard misses and designed a strict 5-level description ablation: `A0` raw instruction, `A1` visual appearance only, `A2` appearance + macro screen region (e.g., `"top-left of screen"`), **`A3` appearance + strong relative anchor (e.g., `"magnifying glass right of search bar"`)**, and `A4` a verbose 4-part protocol:

| Description Recipe | Single-Shot Ortho `ortho_5x11` | Progressive Zoom `zoom_3stage` | Union of Both | Accessibility-Only Icons (`n=9`) |
| :--- | :---: | :---: | :---: | :---: |
| `A0` Raw instruction | `13.3%` (4/30) | `33.3%` (10/30) | `46.7%` | **`0%` (0/9)** |
| `A1` Visual appearance only | `50.0%` (15/30) | `66.7%` (20/30) | `76.7%` | `89%` (8/9) |
| `A2` Appearance + macro region | `66.7%` (20/30) | **`60.0% ↓` (18/30)** | `76.7%` | `89%` (8/9) |
| **`A3` Appearance + relative anchor** | **`73.3%` (22/30)** | **`76.7%` (23/30)** | **`83.3%`** | **`100%` (9/9)** |
| `A4` Verbose 4-part protocol | `73.3%` (22/30) | **`70.0% ↓` (21/30)** | `80.0%` | `100%` (9/9) |

Two counterintuitive findings:
1. **Macro spatial cues (`A2`) break local zoom**: Saying `"upper-middle of screen"` helps full-screen localization, but once cropped into a zoomed view, `"left side of the full screen"` clashes with the widget's relative position inside the crop—pulling `zoom_3stage` down by **`-6.7%`**. Only **`relative_anchor` is scale-invariant**, holding true both before and after zoom.
2. **Verbosity hurts (`A3 > A4`)**: Without chain-of-thought, a lightweight decision head cannot digest long prose; the 4-part protocol dilutes attention and trails the crisp 2-field `A3` by **`-6.7%`**.

---

## 2. The "2-Image Golden Ceiling" of Non-CoT Models: A 3rd Image Lowers Accuracy

During local zoom refinement (`n=49` L1 initial 0%-hit offset misses), intuition suggests "more context is better—full screen overview + same-row wide strip + macro close-up must be rock-solid." Measured results slapped that intuition down hard:

| Image Pairing Strategy | Recovery Rate on `49` Misses | Tiny Icons (`tiny`, `32` items) | Input Tokens / Call |
| :--- | :---: | :---: | :---: |
| `R1` Macro close-up only (`1` image) | `75.5%` (37/49) | `30/32` | `1,218 tok` |
| **`R2` Same-row wide strip w/ red box + macro close-up (`2` paired images)** | **`95.9%` (47/49, `+20.4pp`!)** | **`32/32` (`100%`)** | **`2,010 tok`** |
| `R3` Full screen + same-row wide strip + macro (`3`-image ladder) | **`89.8% ↓` (44/49, `-6.1pp`)** | — | `2,884 tok` (`+43%`) |

- Why did `2` images surge **`+20.4pp`** over `1`? Pure macro crops slice off the row's title, avatar, or left-hand label, stripping away the semantic anchor when a column contains identical switches or icons. Pairing it with a red-boxed same-row strip immediately rescued all `10` unanchored misses.
- Why did `3` images drop **`-6.1pp`** while costing `+43%` more? We replicated the exact same pattern on a separate `12`-item test (`2` images `10/12` > `3` images `9/12`): **for single-pass non-CoT models, `2` images is the golden sweet spot for cross-image attention; cramming in a 3rd image only injects attention-switching noise.**

---

## 3. The `0.000066` Borderline "Split-Vote Trap" & Spatial Area-Field MRI

While tuning macro refinement, we hit a dramatic real failure: a tiny icon landed smack on the horizontal divider splitting `top` and `mid`, yielding the following output distribution:
- `P(top) = 25.01%`
- `P(mid) = 36.3779%` (combined valid mass = **`61.4%`**!)
- `P(none) = 36.3845%`

Because valid probability mass got split cleanly in half across the grid line, **`none` stole `argmax` by a razor-thin `0.000066` (`0.0066` percentage points)**—turning a sure hit into a false `"not found"`!

To see what the Decision model was actually computing internally, we ran an **MRI probe experiment**: remove `none` and force a 2D `3×3` grid selection on a circular avatar centered over the 4-way intersection of cells `1 / 2 / 4 / 5`. The model output **`36.8% / 34.3% / 12.9% / 10.8%`**—**nearly proportional to the true visual area of the avatar falling inside each cell!**

That proved borderline probabilities are not "hesitation"—they are a **native sub-pixel spatial area field**. We rebuilt our decoder around two principles:
1. **Anti-split-vote abstention**: Abstain only when `P(none) >= 0.50`, rather than making a single split cell fight `none` head-to-head;
2. **Local `±1` neighborhood soft centroid**: Compute a probability-weighted centroid over the primary peak and its immediate neighbors—even on a coarse `3×3` grid with `93px`-wide cells, a single hop recovered the circle center within **`6.5px`**, cutting tiny-widget median error by **`-38%`** (`28.2px → 17.5px`)!

---

## 4. Five Counterintuitive Visual, Linguistic & API Bias Quirks

1. **Center-Circle Gravity Trap**
   - On `12` tough macro-offset items, we drew a prominent `95px` cyan circle in the middle of the canvas to represent the `center` choice. Across `1`, `2`, or `3` hops, accuracy **stayed deadlocked at `33.3%` (`4/12`)**—the bright center circle created a visual saliency black hole that locked the model onto `center` for 3 straight hops.
   - Deleting the circle completely in favor of an unbiased `3×3` orthogonal grid instantly jumped the exact same `12` items from **`33.3%` to `83.3%` (`10/12`)**!
2. **Explicit `"uncertain"` 3-Way Collapse (`0/250`)**
   - In an `n=300` verifier ablation offering `["accurate", "uncertain", "inaccurate"]` so the model could hedge when unsure, it picked `"uncertain"` **`0 / 250`** times across all emitted tap checks! Lightweight decision heads strongly avoid middle hedge labels; switching to continuous binary probability (`noul`) yielded **`0.9488`** existence AUROC and `95.12%` precision at `t >= 0.75`.
3. **1D Orthogonal "Ghost Intersection" & `0.63%` Perfect Self-Check Fingerprint**
   - Factorizing a 2D grid into independent 1D row and column queries saves tokens and raises accuracy, yet when two identical icons sit on different rows and columns, the model can select "Icon A's row + Icon B's column," fabricating an empty "ghost intersection."
   - From error logs we extracted its **exact contradiction fingerprint**: Stage 1 strongly confirms presence (`s1_vis >= 0.65`), yet the cropped intersection comes back completely empty (`s2 = None`). Triggering a single 2D joint fallback only when this fingerprint fires had a trigger rate of just **`0.63%` (`4` items)** across full `dev 638`, rescuing **`4/4` (`100%`)** with `0` false triggers on negative items.
4. **Hidden 0-Based Choice-Slot Collision in OpenAI `/v1/decisions` (`8.3% → 100.0%`)**
   - When cross-validating 7-Color Dual-Image SoM on OpenAI `gpt-6-luna /v1/decisions`, we naturally numbered `24–50` boxes `1..N` and passed `choices = ["1", "2", ..., "N", "none"]`—only for accuracy to crash to **`2/24` (`8.3%`)**, with **`22/24` items shifted cleanly by `+1` at `0.85–0.98` confidence** (even the final box `35` landed on index `35`, `"none"`, at `0.97`!).
   - Root cause: internally, the server maps `choices` to **0-based integer slots `0, 1, 2, ...`** on the classification head. Reading digit `k` off the image and emitting slot `k` collided with `choices[k] == str(k+1)`. Simply putting `"none"` at index `0` (`["none", "1", "2", ..., str(N)]`) aligns `choices[k].value == str(k)`, catapulting the exact same `6`-screen `24–50`-box benchmark from `8.3%` to **`24/24` positives + `4/4` negative abstentions = `28/28` (`100.0%`)** (and the `0..N-1` variant peaked at **`0.94`** mean confidence!).
5. **Visual Digit Priming Hijacking Grid Columns (`75.0% → 91.7%`, `0` Mis-taps)**
   - Porting 2-stage progressive zoom to OpenAI `gpt-6-luna /v1/decisions`, when targeting soft-keyboard letter `t` (whose keycap carries a tiny hint digit `5` in the upper-right corner while sitting cleanly in Stage 2 **row 4, column 1**), the model nailed `r4` yet let the keycap's `5` hijack the column straight to **`c5`** (landing on `u`)—even after deleting `"with small digit 5 above"` from the prompt, the printed digit `5` in the image alone still hijacked the 0-Token head!
   - The fix is disarmingly simple: state explicitly in the prompt and choices that **column and row numbers refer strictly to the grid coordinates printed on the outer black border—never digits printed inside the UI or on keycaps**, and clarify **cyan vertical lines divide columns; orange horizontal lines divide rows**. That single 100% generic tweak fixed `t` immediately and also rescued two off-by-1 misses across `11` pure-black top-bar rows, lifting the `12` dense targets from `9/12` to **`11/12` (`91.7%`)**, **`11/11` (`100%`) emit precision** with `0` mis-taps, and halving mean offset (`27.6 → 13.3/1000`).

---

## 5. Prompt Micro-Tweak "Butterfly Effects" (Every Rule Backed by Data)

| Micro-Tweak Experiment | Before vs. After | Quantified Impact | Extracted Hard Rule |
| :--- | :--- | :--- | :--- |
| **Ban Negative Parentheticals** (`d2_autonomy_exp`) | Pure positive target description vs. adding `(excluding store reviews / Q&A)` | Distractor false-positive score **surged `0.3207 → 0.8774`**! | **Never write negative parentheticals in decision queries** (excluded words visually activate the very distractors you want ignored) |
| **3-Part Intent Template** (`intent_ab_exp`, `7` screens) | Static label `"Search button"` vs. `[Prior action/state] + [Step business goal] + [Abstract widget role]` | False positives on pages lacking a submit button plunged **`0.969 → 0.0057`** and **`0.912 → 0.0138`** | In blind orchestration without known copy, 3-part situational intent activates short-horizon reasoning |
| **Minimal `criteria` Denoising** | Full explanatory sentences per option vs. trimmed to `Image 2, col 3.` | `-12.7%` tokens; borderline confidence **`36.4% → 58.8%`** | Cleaner choice labels produce sharper probability distributions |
| **Relax Tap-Center Strictness** | Demanding `"exact geometric center"` vs. `"center not required; safely inside the control is enough"` | Flipped offset-box abstentions to hits; center error **`62.4px → 18.4px`** | Never enforce harsh geometric perfectionism on tapping tasks |
| **Full Edge-Visibility Clause** | `"Is the widget present?"` vs. `"Fully visible, unclipped by screen edge or bottom bar, and directly tappable?"` | False positive on a clipped icon showing only a `4px` top arc dropped **`0.7673 → 0.0155`** | Eliminates deadlocks on half-clipped edge widgets ("visible yet untappable") |
| **`2×` Upsampling Free Lunch** | Decisions API bills strictly by `low / medium / high` resolution tier | `2× LANCZOS` upscaling on local crops: **`+0` token cost**, far crisper small text | Master API billing physics—never leave free legibility on the table |
| **Grid Border-Index Disambiguation** (`luna_zoom_exp`, `12` dense) | Standard `"Image 2, col 5"` vs. explicit `"outer black-border grid index, NOT UI/keycap digits"` + cyan/orange lines | `12` dense targets **`9/12 → 11/12` (`91.7%`)**, emit precision **`11/11` (`100%`)**, mean offset **`27.6 → 13.3`** | Isolate border labels from in-UI digits whenever grids use pure integers |
| **Free Piggyback Sentinels** | Piggyback `4` popup/anomaly/safety-line binary checks onto routine grounding calls | Mean shift in primary scores only **`Δ=0.0009`**; marginal cost **`$0.000039/step`** | Piggyback global anomaly guards onto routine grounding at zero added latency |

*(One more delightful surprise: on a dark UI, a pure-black avatar had literally zero pixel difference against the pure-black background and stumped every grounding strategy. Adding just one phrase—"the pure-black placeholder area directly left of the nickname, vertically aligned with the avatar above"—enabled the model to infer spatial alignment and land only `21.5px` from the true center!)*

---

## 6. Logical Reasoning Ceiling of `gemini-decision-2` (`7` Tiers × `35` Probes)

To give orchestrator LLMs crisp boundaries on what can safely be delegated to `decision_ask / decision_filter` versus what must be computed in Python, we built a **`7`-tier × `35`-probe stress suite** combining `4` real-device screenshots with pure-text logic problems:

- **L1–L6 Clean Sweep: `25 / 25` (`100%`)**
  - Rock-solid zone (`0.95–0.999` confidence): visual-text abstract concepts, OCR typo tolerance (recovering the true meaning of heavily garbled promotional text at `0.954`), cross-row field comparisons, sarcastic review sentiment, text-assisted single-step price comparison, exact 3-digit multiplication (`137×246=33702` vs. `33712`, both `0.994`), knights-and-knaves logic puzzles, 5-person circular seating with multi-constraint scheduling, and counterintuitive temporary rules.
- **L7 Extreme Cliff (`7 / 10`) pinpoints `3` hard no-go zones**:
  1. **Multi-step decimal exact boundaries**: `7×18.7 + 4×23.4 - 35 + 8.5 = 198.0 > 198?` → failed (miscalled `True` at `0.601`);
  2. **Pure-vision compound division unit-price math (no text assist)**: reading pack count × sheet count directly from an image and dividing total price to pick the cheapest → failed;
  3. **Exact counting over long lists (`>10` items)**: counting rows satisfying two conditions across `20` items (true count `7`, miscounted as `8`); plus a `12`-step deep navigation-stack trace whose confidence dropped to `0.408`.

### The Golden Division of Labor Written into System Prompts (`Decision` vs. `Python`)
- **Delegate confidently to Decision models**: visual-text semantic checks, abstract widget grounding, active/selected highlights, OCR typo tolerance, sarcasm and contextual judgment, `2–3`-condition single-item filtering, and single-step action choice.
- **Never guess—always compute in the Python sandbox**: ① multi-step decimal arithmetic and unit-price division; ② long-list counting (proper pattern: `decision_filter` tags each item → Python `len()` tallies); ③ long-horizon multi-step state memory.
