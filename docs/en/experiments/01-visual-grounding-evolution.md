# Experiment 01 · Visual UI Grounding & Cross-Vendor Benchmarks: Generative Direct Coordinates vs. Three Generations of 0-Token Decision Grounding

> **Language**: **English** | [简体中文](../../zh-CN/experiments/01-visual-grounding-evolution.md)

> **Core Engineering Question**: Modern generative multimodal models (both `gpt-6-luna` and `gemini-3.5-flash-lite`) are already remarkably accurate when **emitting coordinates directly after viewing a screenshot** (both achieve `100%` on ultra-dense tiny widgets). Yet full generative inference takes `3–5s` per step and carries heavy vision-token overhead—far too slow and costly for high-frequency tapping, card extraction, and piggyback popup guards inside multi-step scripts where the main orchestrator runs without looking at screenshots.
>
> Toco's visual grounding research therefore focuses on a sharply defined systems problem: **How do we push grounding accuracy to near-zero blind spots under a lightweight Decision API ("0 output tokens, no chain-of-thought, `~1s` latency, ultra-low cost")—without locking our entire architecture into a single vendor's coordinate-training advantage?**

---

## 1. Foundation: Automated ADB Tree + Screenshot Labeling for a 1,200-Item Zero-Leakage Benchmark

Systematic evaluation across models and grounding architectures cannot rely on ad-hoc eyeball spot-checks. We built an automated sample-collection and labeling pipeline combining Android ADB layout trees with synchronized screenshots, then ran two rounds of decontamination to freeze two benchmarks:

- **v2 General Baseline (`100` screens / `158` targets)**: Captured on Pixel 8a (`1080×2400`), combining `40` custom-built controlled native screens (`64` targets, every one physically tap-verified via ADB to confirm the actual event receiver) + `60` real-world app screens (`94` targets, annotated from XML layout structure) for cross-model screening.
- **v3 1,200-Item Zero-Leakage Benchmark (`213` screens / `1,200` items)**: Spans `32` real-world app categories and `20` controlled custom layout families (`1,100` positive targets + `100` negative abstention items), strictly group-isolated by app family into `dev (638) / validation (185) / test (377 sealed)` with zero cross-split leakage.
- **Unexpected Finding (`6%` Real-World XML Corruption Rate)**: Even when extracting XML directly from the OS, independent visual QA intercepted **`6.0%` (`46` / `761`)** real-app candidates as ghost, occluded, or drifted-box corrupted items (such as buttons hidden behind a modal popup yet still lingering in the XML tree), while bridging `78` abstract icons whose labels existed only in accessibility descriptions.

---

## 2. Generative Direct Coordinates & Open-Source Local Grounding Models

First, we mapped the true ceiling of **"view screenshot, emit coordinates directly"**—covering cloud flagship/lightweight generative models alongside `4` local, zero-API-cost open-source GUI grounding models (benchmarked on a single RX 7900 XTX):

### 1. v2 158-Target Benchmark (Cloud Generative vs. Local 500M–4B GUI Grounding Models)

| Model (1-Shot Raw Screenshot) | Size / Deployment | Latency (P50) | Custom Native (`64`) | Real-World Apps (`94`) | Key Observations |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`gemini-3.5-flash-lite`** *(valid API calls)* | Cloud lightweight | `~4.7s` *(free tier)* | **`100%` (61/61)** | **`92.2%` (83/90)** *(icon-only `91.2%`)* | **`94.3%` emit precision; outperforms every 4B open-source specialist** |
| **`Gemini 4 Hydrogen`** | Cloud flagship | `2.3s` | **`100%` (64/64)** | **`89.4%` (84/94)** | Standard orchestrator direct-coordinate baseline |
| `KV-Ground` | Local 4B (`9.05 GiB`) | `2.95s` | `100%` (64/64) | `86.2%` (81/94) | Offline zero-cost, yet still >10pp short of zero blind spots |
| `Holo2` | Local 4B (`9.02 GiB`) | `2.20s` | `98.4%` (63/64) | `86.2%` (81/94) | 4B surpasses 2B in both speed and accuracy |
| `MAI-UI` | Local 2B (`4.55 GiB`) | `2.69s` | `100%` (64/64) | `80.9%` (76/94) | — |
| `Vocaela-2` | Local 500M (`1.13 GiB`) | **`0.39s`** | `95.3%` (61/64) | `66.0%` (62/94) | Ultra-fast, but degrades steeply on complex real-world UIs |

> **Audit Note (What Actually Caused the Remaining Real-App Misses)**:
> Manual review of the remaining "misses" from `gemini-3.5-flash-lite` (`92.2%`) and `Hydrogen` (`89.4%`) across the `60` real-world app screens showed that **the vast majority were not coordinate misses by the models, but labeling artifacts from v2's automated ADB XML extraction**—for example, abstract strings residing solely in the accessibility screen-reader tree (such as a gallery thumbnail labeled `"Photo taken on YYYY-MM-DD"` or concatenated multi-line to-do descriptions), or boundary mismatches between XML container boxes and visual hit targets. In short: **on visually clear real-world targets, modern lightweight models like `Flash-Lite` are already very close to the ceiling for direct coordinate prediction.**
>
> Based on this evidence (reinforced by the `100%` score on the `12` ultra-dense targets below plus `crop_zoom` automatic coordinate remapping), Toco **officially enables direct `[0..1000]` normalized coordinate output uniformly for both flagship and lightweight models whenever they have viewed the frame**, retiring outdated rules that barred smaller models from emitting coordinates directly.

### 2. 12 Torture-Test Ultra-Dense Tiny Widgets: Generative Resolution & Coordinate-System Ablation (`gpt-6-luna` & `3.5-flash-lite`)

To probe the small-icon limit, we curated **`12` torture-test ultra-dense tiny widgets** (tightly packed `70px` thumbs-up/down icons, corner back arrow, search-bar clear `⊗`, single soft-keyboard key `t`, bottom-right FAB, shopping cart with `99+` badge) and benchmarked OpenAI `gpt-6-luna` (Chat generative mode) alongside `gemini-3.5-flash-lite`:

| Generative Model & Config (`12` Ultra-Dense Targets) | Strict In-Box Hit Rate | Mean Center Offset (`0..1000`) | Key Findings |
| :--- | :---: | :---: | :--- |
| **`gpt-6-luna` · `detail="original"` + Native Pixels** | **`100.0%` (12/12)** | **`3.7 / 1000`** | **Highest precision overall (~4px-grade)!** `70px` like icon error `1.0`, clear `⊗` `1.4` |
| **`gpt-6-luna` · `detail="high"` + `0..1000`** | **`100.0%` (12/12)** | **`6.2 / 1000`** | Normalized coordinates are immune to silent downscaling under `detail="high"` |
| **`gemini-3.5-flash-lite` · `0..1000` + `crop_zoom`** | **`100.0%` (12/12)** | **`6.8 / 1000`** | Already `12/12 (7.2/1000)` in 1-shot; local zoom w/ auto-remapping tightens center alignment with zero regressions |
| `gpt-6-luna` · `detail="high"` + Native Pixels | `83.3%` (10/12) | `26.2 / 1000` | **Key mechanistic finding**: `detail="high"` caps around `~2,500` patches, silently downscaling a `1260×2736` frame to `~0.833×` and introducing a global `0.84×` pixel-scale drift on 2 items |
| `gpt-6-luna` · `detail="original"` + `0..1000` | `66.7%` (8/12) | `14.4 / 1000` | Forcing mental rescaling to `0..1000` on native high-res frames performs worse than native pixels |

We also tested wrapping local 4B models in a fixed center-crop 2-stage zoom pipeline: scores actually dipped slightly (`Vocaela` `71→69`, `KV-Ground` `81→79`), because when a weak local model misses Stage 1, the target often falls outside the crop window. By contrast, strong semantic lightweight models like `3.5-flash-lite` apply `crop_zoom` only on dense targets they are already aiming near, delivering `12/12` precision tightening with zero regressions.

---

## 3. Three Generations of 0-Token Decision Grounding (Powering Blind High-Frequency Scripts)

Generative models are accurate, yet `3–5s` per tap and full multimodal generation tokens do not scale when an orchestrator executes a `30–100`-step Python script at speed inside a sandbox. Underneath, the runtime needs a lightweight Decision API with **0 output tokens, no chain-of-thought, `~1s` latency, `~$0.0002` per call, and free piggyback popup/safety-guard checks**.

To cover **multiple capability tiers and vendors of 0-Token decision models**, we evolved and validated three complementary architectures:

### Generation 1: Progressive Expanding Zoom + Split-Vote Soft Centroid (Zero-Blind-Spot Fallback for Weak Raw-Image Decision Models)

For lightweight 0-Token decision models that cannot localize on raw screenshots directly (such as 1st-gen `gemini-decision-1`, which scores just `25%` on raw images), we decomposed localization into rock-solid multiple-choice and binary visual judgments:
- Iterated through `4` base grid families on v3 `dev (638 items)` (`grid_5x11` `87.3%`, `ortho_5x11` `86.8%`, `stagger_4x9` `88.7%`, `zoom_3stage` `91.22%`), then fused paired 2-image macro context, adaptive high-contrast palettes, split-vote soft centroid decoding, and a 1D ghost-intersection self-check (detailed in [Experiment 02](02-decision-model-insights.md)) into **`d1_expand_v2_guarded`**.

![2-Stage Progressive Expanding Zoom: Actual Images Sent to the Decision Model](../../assets/grounding_progressive_zoom_en.png)

| Strategy | Split (Items) | Overall Accuracy | Emit Precision (Hits / Taps) | `tiny` Icons | Latency (P50) | Amortized Cost / Item |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| Legacy baseline `ortho_5x11` | `dev` (`638`) | 86.83% | 92.42% | 65.1% (28/43) | 3.70s | `$0.00019` |
| Legacy champion `zoom_3stage` | `dev` (`638`) | 91.22% | 95.65% | 51.2% (22/43) | 6.59s | `$0.00035` |
| **`d1_expand_v2_guarded`** | `dev` (`638`) | **97.02%** | **97.41%** | **100% (43/43)** | **3.61s** | **`$0.00028`** |
| **`d1_expand_v2_guarded`** | **`validation` blind (`185`)** | **98.92% (183/185)** | **100.00% (166/166)** | **100% (12/12)** | **3.56s** | **`$0.00027`** |

- Across `dev + validation`, **55/55 (`100%`)** tiny widgets (`≤66px`) with zero misses; **`82/82` (`100%`)** on the physically tap-verified real-device subset; **`166` emitted taps with `0` mis-taps** on the `185`-item blind validation set—delivering a rock-solid zero-blind-spot fallback for weak-grounding decision models.

### Generation 2: 21-Color Attention Study & 7-Color Solid-Fill Dual-Image SoM (Vendor-Agnostic Decoupling)

Two-stage zoom is rock-solid, but requires 2 sequential HTTP calls (`~3.5s`). To hit single-shot grounding **without depending on any vendor's coordinate-training advantage**, we paired a lightweight local UI widget detector in offline experiments (`GPA-GUI-Detector`, YOLO11m `40.6MB`, `~0.19s/frame` on Apple Silicon CPU; *Note: used strictly for offline experimental evaluation—this repo bundles neither its weights nor `ultralytics`, since upstream `ultralytics` / `OmniParser` are AGPL-3.0; for production Dual-Image SoM deployment, substitute an Apache-2.0 detector or pure ONNX Runtime inference*) with color-coded box tags for a single-pass choice by the decision model:

> **Methodical Detail — VLM Color Discriminability Mini-Study**: Before choosing box colors, we surveyed naming and discrimination benchmarks across `6` major multimodal models on `330` Munsell + `957` XKCD color swatches: all VLMs spontaneously converge on **`21` high-stability core colors**; optical secondary `Cyan` unexpectedly falls out of the Top 20, while `Pink` surpasses both `Red` and `Orange` in the top tier. Meanwhile, pure white borders vanish on light UIs (confidence plunges from `0.994` to `0.27`). This distilled into a **7-color high-saturation palette**.

Building on this, we designed our original **"7-Color Matching Solid-Fill Dual-Image SoM"**:
- **Image A**: Original screenshot with hairline 7-color borders only—zero occlusion of text or icons;
- **Image B**: Matching solid color fills at the exact same boxes with oversized bold labels centered inside (originally a 22-character confusion-free short code, later unified to slot-aligned pure integers `1..N` in the cross-vendor graduation study below), eliminating the chronic problem of crowding tags around `70px` dense icons; if the detector misses a widget, the model outputs `none` and falls back to progressive zoom automatically.
- Across **`12` apps and `86` items** over 4 progressive evaluation rounds (including `89`-box dense screens and zero-literal-keyword blind orchestration), it delivered **zero mis-taps and `36/36` (`100%`) 3-way routing accuracy** (`2.29s` / `$0.00068` for 6 parallel queries on a single screen).

![7-Color Dual-Image SoM: Paired Images Sent to the Decision Model](../../assets/grounding_dual_som_en.png)

### Generation 3: Raw-Image `50×50` Peak-Expectation Decoding & Cross-Vendor `/v1/decisions` Deep Ablations

When next-generation `gemini-decision-2` arrived, we tested a zero-overhead fast path that **drops both detectors and overlays completely**: pass a single raw screenshot, discretize X and Y into 50 bins each in parallel, and decode coordinates via primary-peak local expectation.

To verify whether this path locks us into one vendor, we pitted `gemini-decision-2` against **OpenAI `gpt-6-luna` (`/v1/decisions` 0-Token decision mode)** on the exact same **`12` torture-test ultra-dense tiny widgets** (including 5 `detail="original"` native-pixel variants):

| 0-Token Decision Model & Grounding Strategy (`12` Dense Targets) | Strict In-Box Hit Rate | Mean Offset / Latency | Key Takeaway |
| :--- | :---: | :---: | :--- |
| **`gemini-decision-2` · Raw Image `50×50` (`0..1000`)** | **`100.0%` (12/12)** | **`9.6 / 1000` · `~1.1s`** | **0-Token raw-image champion!** Single call incl. popup sentinel is `$0.00020`; holds **`28/28` (`100%`)** across 6 apps / 28 items (mean offset `8.12`) |
| **OpenAI `gpt-6-luna /v1/decisions` · 7-Color Dual-Image SoM (Slot-Aligned Pure Integers)** | **`100.0%` (12/12)** | **`~1.6s / screen`** | **Full graduation!** Scales across 6 screens (`24–50` boxes) to **`24` pos + `4` neg abstentions = `28/28` (`100%`)** (see slot-alignment study below) |
| **OpenAI `gpt-6-luna /v1/decisions` · 2-Stage Progressive Zoom (Border Disambiguation)** | **`91.7%` (11/12)** | **`13.3 / 1000` · `~3.2s`** | **Zero-detector cross-vendor validation!** Emit precision **`11/11` (`100%`)** (up from `9/12` untuned; sole unemitted item honestly abstained `none` in Stage 2 with zero mis-taps; negatives `2/2`) |
| OpenAI `gpt-6-luna /v1/decisions` · 7-Color Dual-Image SoM (Legacy 22-char → 2-char codes) | `91.7%` (11/12) | `~1.6s / screen` | Drops to `19/24` (`79.2%`) on 24-item expansion; misses cluster on 2-char `3*` labels from box #23 onward |
| OpenAI `gpt-6-luna /v1/decisions` · Raw Image `50×50` Native Pixels (`high` / `original`, single-target) | `66.7%` (8/12) | `28.5 ~ 43.0` | Regardless of pixel centers, intervals, or single-target queries, the 0-Token head plateaus at `7–8/12` on edge tiny targets |
| OpenAI `gpt-6-luna /v1/decisions` · Raw Image `50×50` (`0%–100%`) | `33.3%` (4/12) | `55.7` | Percentage scale misaligned |
| `gemini-decision-1` · Raw Image `50×50` (`0..1000`) | `25.0%` (3/12) | — | Gen-1 lacks raw-image grounding; reaches `98.92%` blind via progressive zoom |
| OpenAI `gpt-6-luna /v1/decisions` · Raw Image `50×50` (`0..1000` / `0..1`) | `0.0% ~ 8.3%` (0–1/12) | `97.1 ~ 109.4` | Stark contrast to its `12/12` Chat generative mode: the 0-Token head relies heavily on Dual-Image SoM decoupling |

### Graduation Deep Dive: Taking OpenAI `/v1/decisions` Dual-Image SoM from `8.3%` to `28/28` (`100%`)

While diagnosing the sole miss (`T10`, 2-char tag `3A`) in legacy Dual-Image SoM, we ran a strict single-variable ablation across 4 label codebooks on **`6` real-device high-density screens (`24–50` boxes/screen; `24` positive + `4` negative abstention items)** and reverse-engineered a hidden internal mechanism in OpenAI `/v1/decisions`:

| Codebook & Choice Order (7-Color Dual-Image SoM · 6 Screens, `24–50` Boxes) | Full `24` Positives | Classic `12` Dense | Box `23–50` Stress Zone (`11`) | Mean GT Confidence `gt_p` | `4` Neg Abstentions |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **🏆 `gemini-decision-2` · Pure Integers `1..N` + `none` First (`medium`)** | **`24/24` (`100%`)** | **`12/12` (`100%`)** | **`11/11` (`100%`)** | **`0.99` (near-saturated)** | **`4/4` (`100%`)** |
| **🏆 `gpt-6-luna` · `E1` Pure Integers `1..N` + `none` First (`high` / `original`)** | **`24/24` (`100%`)** | **`12/12` (`100%`)** | **`11/11` (`100%`)** | **`0.81 ~ 0.82`** | **`4/4` (`100%`)** |
| **🥇 `gpt-6-luna` · `E2` Pure Integers `0..N-1` + `none` Last (`high`)** | **`24/24` (`100%`)** | **`12/12` (`100%`)** | **`11/11` (`100%`)** | **`0.94` (OpenAI peak)** | `3/4` |
| `gpt-6-luna` · `E3` Letters First (`A..Z` + `a..z`, `none` first) | `22/24` (`91.7%`) | `11/12` (`91.7%`) | `9/11` | `0.70` *(case confusion)* | — |
| `gpt-6-luna` · `A` Legacy 22-char → 2-char `33..4A` | `19/24` (`79.2%`) | `8/12` (`66.7%`) | `7/11` | `0.49` | — |
| `gpt-6-luna` · `B` 55 Single-Char Alphanumeric (`1..9` at slots `0..8`) | `19/24` (`79.2%`) | `9/12` (`75.0%`) | `10/11` | `0.49` *(digits all `+1` shifted)* | — |
| `gpt-6-luna` · `D` Pure Integers `1..N` + `none` Last (**Misaligned Slots**) | **`2/24` (`8.3%`)!** | `2/12` (`16.7%`) | `0/11` | `0.13` *(22/24 cleanly `+1`)* | — |

- **Root Cause (0-Based Choice-Slot Collision)**: Internally, OpenAI `/v1/decisions` maps the `choices` array by **`0, 1, 2, ..., K` (0-based integer slots)** straight onto the classification head. When given `["1", "2", ..., "35", "none"]`, `choices[6]` is actually `"7"` and `choices[35]` is `"none"`. The model accurately read `6` and `35` off the image and emitted slot `6`/`35` directly, causing **`22/24` items to shift cleanly by `+1` at `0.85–0.98` confidence**! (Control tests confirmed Gemini Decisions uses a named `criteria` dictionary and is completely invariant to whether `"none"` comes first or last.)
- **Universal Cross-Vendor Fix**: Order `choices` identically as **`["none", "1", "2", ..., str(N)]` (`none` occupies slot `0`, boxes run `1..N`)**. Zero side effects on Gemini; zero-offset direct slot alignment `choices[k].value == str(k)` on OpenAI. With the exact same pure-integer codebook untouched, **Google `gemini-decision-2` (`28/28`, mean confidence `0.99`) and OpenAI `gpt-6-luna` (`28/28`, mean confidence `0.81`) both achieve a clean sweep**, eliminating upper/lowercase confusion while scaling effortlessly as single tokens.

Along the way, we also refuted three seemingly reasonable ideas: ① Raw-image decimal `10+10` querying tens and ones digits in parallel scored only **`3/12`** (independent parallel queries cannot coordinate); ② Adding black graduated tick-mark borders around raw images scored **`0/12`** (breaks native coordinate scale); ③ Replacing `choice_50` with ordinal `score_50` scored just **`7/14` (`50%`)** (long-tail baseline noise drags edge targets toward center, and OpenAI `score` hard-caps at `10` bins), whereas `choice_50` primary-peak local expectation hit **`14/14` (`100%`)**.

> **Supplementary Benchmark — Cross-Vendor Tuning & Miss-Recovery Trade-offs for 2-Stage Zoom**:
> - Running 2-stage progressive zoom directly on `gpt-6-luna` initially scored `9/12` (`9/10` emit precision), tripping over two 0-Token classification quirks: **the tiny digit `5` printed inside a keycap hijacking the grid column index** and off-by-1 counting across `11` pure-black rows. Adding one generic border-disambiguation sentence (detailed in [Experiment 02 · Section 4](02-decision-model-insights.md)) lifted it to **`11/12` (`91.7%`)**, **`11/11` (`100%`) emit precision**, and `13.3/1000` mean offset.
> - **Tiered Miss Recovery**: If Stage 1 judges the target absent (`vis < 0.25`), fail fast back to the orchestrator or scroll—never spin blindly. Trigger heavy fallback **only on self-contradiction ("Stage 1 high-confidence present, yet Stage 2 crop returns `none`")**: for tail misses off by 1–2 grid cells, widening in place to a **full-width wide window (`1080×720`) before shrinking back to `350×350` (`+2` calls)** gives `>3×` larger field of view than restarting a full-screen `2×3` coarse grid—faster and steadier. If fallback still abstains, immediately hand back the high-res frame to the orchestrator for direct tapping instead of nesting serial retries endlessly.

---

## Final Production Grounding Router (Balancing Speed, Cost & Cross-Vendor Portability)

Combining all generative direct-coordinate and 3-generation 0-Token benchmarks, Toco converges on a clean, pluggable tiered router:

1. **Direct Visual Tap (`$0` extra calls)**: Whenever either the flagship orchestrator or a lightweight model has **already viewed the current screenshot**, both are free to emit `[0..1000]` normalized coordinates directly (optionally paired with `crop_zoom` auto-remapping on ultra-dense icons);
2. **Blind Script Execution · Tier 1 (`$0` / `~220ms`)**: When `exact_text` is specified, run local zero-cost OCR exact matching first (with prefix stripping for dark line-art icon artifacts);
3. **Blind Script Execution · Tier 2 (`~$0.0002` / `~1.1s`)**: For pure icons, OCR misses, or semantic targets, route seamlessly to `gemini-decision-2` raw-image `50×50` primary-peak expectation (with auto-zoom refinement on bimodal/wide distributions plus free piggyback popup guards);
4. **Cross-Vendor / Weak-Raw-Image Alternatives**: One-switch fallback to **Slot-Aligned Pure-Integer 7-Color Dual-Image SoM** (**`28/28 = 100%`** on both Google and OpenAI across 6 screens of `24–50` boxes) or **Progressive Expanding Zoom** (zero detector, `98.92%` blind on Gemini / `11/12` on OpenAI, both maintaining **`100%` emit precision with zero mis-taps**)—ensuring Toco is never locked into any single vendor's model bonus.
