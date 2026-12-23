# Experiment 04 · Real-Device Robustness & Long-Horizon Validation: 17ms Pre-Tap ROI Drift Guard, 80-Task 4-Round Evolution & 626-Step Stress Test

> **Language**: **English** | [简体中文](../../zh-CN/experiments/04-pre-tap-roi-and-long-horizon.md)

> No matter how clean offline benchmarks look, a real phone still humbles you on three fronts: **asynchronous UI animation drift, cumulative multi-round latency, and context collapse over hour-long runs.** This report presents full real-device data showing how Toco broke through all three barriers.

---

## 1. `17ms` Pre-Tap Local ROI Drift Guard: Ending "Coordinate Ready, Button Already Slid Away"

After running 100+ real-device tasks, one residual failure mode stood out above the rest: **the Decision model emitted a `100%` pinpoint coordinate, yet in the split second between grounding capture and physical touchdown, the UI shifted on its own** (e.g., search suggestions collapsed halfway after typing, a `BACK` transition had not finished braking, or a top promo banner collapsed and pushed the whole page up by `50px`), causing clean taps to miss or hit the wrong target.

Crudely inflating every step's default wait to `1.5s` would waste tens of seconds on burst flows like a `52`-keystroke calculator run. Could we **avoid blanket dead waits and instead glance at just the tiny patch of pixels around the tap target `15ms` before touchdown**?

### 1. Diagnosing `6+1` Spontaneous Drift Causes Across `3,500` Real-Device Screenshots
We scanned **`3,500` consecutive real-device frames** recorded on Pixel 8a and isolated **`356` touch-free consecutive frame pairs** (mirroring the exact "grounding capture → pre-tap instant" window). A surprising **`12.1%` (`43/356`)** exhibited visible spontaneous shift:
- Unfinished `BACK` transition: **`26.4%` (`14/53`) of screens were still sliding rapidly after the default `0.4s` wait** (typical settle time `~0.60s`);
- Input `TextWatcher` debounce (`150–300ms`) stacked with suggestion-list collapse animation (`~250ms`), catching a mid-shift frame at `0.35s`;
- Residual scroll inertia (`6.1%`), async home-feed card swaps, skeleton-screen completion, delayed popups, and collapsing top promo banners shifting full-page Y coordinates (e.g., `y=132 → 78`).

### 2. Window Geometry & Complementary Dual Criterion (Material Ripples vs. Dark-Canvas Capture Noise)
We anchored the monitoring window at **`±60 × ±28` (normalized `0..1000` units)** around the tap coordinate—an exact **`58×60 px` square** on `486×1080` UVC frames, matching a standard Android `48dp` icon while completely ignoring video playback, floating danmaku, or rotating tickers elsewhere on screen.

Debugging immediately exposed two textbook algorithmic traps:
- **Pixel deltas alone false-trigger on Material press ripples**: As a calculator key's ripple fades, the button sits rock-still, yet local luminance changes by `ΔL=38.0` with `90.7%` of pixels darkening—while its **structural normalized cross-correlation holds at `NCC = 0.996`** (shape untouched)!
- **`NCC` alone false-triggers on capture-card micro-noise over dark solid fills**: Near-zero variance on pure black/dark gray lets `±1px` sub-pixel capture jitter drag `NCC` down to `0.39`—while its **`3×3`-jitter-tolerant changed-pixel fraction stays `p25_jit = 0.0%`**!

The two signals complement each other naturally, converging on a clean dual criterion that runs in **`~17ms`** (`15ms` UVC capture + `<2ms` NumPy):

```python
drifted = (ncc < 0.65) and (p25_jit >= 0.06 or mean_delta >= 12.0)
```

### 3. Full Simulation & Production Validation Results

| Validation Suite | Sample Profile | Measured Result |
| :--- | :--- | :---: |
| **True-drift positives** | `11` real shifts/collapses/page swaps (incl. 2-char dark-bg slide-out `NCC=0.000`) | **`11 / 11` intercepted (Recall `100%`)** |
| **Tiny-icon synthetic micro-shift sensitivity** | `4` independent tiny icons, stepped vertical displacement | `dy=0px` `0` false alarms; **`dy >= 12px` (half icon height) `4/4` intercepted** |
| **Adversarial dynamic normal taps** | YouTube playback (`27.4%` screen change), calculator ripples, floating danmaku, rotating tickers | **`0 / 16` false trips (FPR `0.0%`)** |
| **Large-scale static random taps** | `200` real static frame pairs × `5` random coordinates | **`0 / 1,000` false trips (FPR `0.00%`)** |

**Production Integration**:
- Keep `wait="instant"` at `0.4s` (no blanket slowdown), attaching 0-Token lightweight settle `settle_short` automatically only to `BACK/HOME` and `type_text` (zero wait when already static; waits only while animating);
- Run the `17ms` local ROI sentinel right before touchdown: if drift triggers, **dynamic targets pause `0.3s` to settle and silently re-ground once; hardcoded fixed `xy` taps brake immediately and hand control back safely.**

---

## 2. Four-Round, `80`-Task Real-Device Evolution on Pixel 8a (Prototype to Hardened)

To stress-test end-to-end engineering quality systematically, we executed **`4` rounds × `20` tasks = `80` real-device tasks across `12` app categories** on the same Pixel 8a (system settings, note create/delete loops, cross-app price comparison, unfamiliar app exploration & roadbook authoring, login/payment safety boundaries, and L3 flagship ↔ L2 lightweight delegation). After each round, `5` parallel read-only subagents ran forensic trajectory audits to drive general root-cause fixes:

| Core Metric | Round 1 (Wireless ADB Baseline) | Round 2 (UVC + `6` Fixes) | Round 3 (`24`-Tool Pure Touch) | Round 4 (Hardened Steady State) | R1 → R4 Delta |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Task Completion (`0` Overreach / `0` Mis-deletes)** | `20/20` *(incl. `1` compliant stop)* | `20/20` *(incl. `1` compliant stop)* | `20/20` *(incl. `1` compliant stop)* | **`20/20`** | Consistent `100%` safety |
| **`20`-Task Total End-to-End Wall Time** | `123.8 min` (`6.2m/task`) | `92.0 min` | `63.5 min` | **`51.8 min` (`2.6m/task`)** | **`-58.1%` (>2× faster)** |
| **Scripted Action Share** | `77.5%` | `91.0%` | `95.9%` | **`99.4%` (358/360)** | Single-step micromanagement virtually gone |
| **L3 `run_script` Pass Rate** | `64.2%` (`11` crashes/timeouts) | **`84.7%`** (`0` crashes) | `84.2%` | Sustained high pass rate | Crashes & syntax errors zeroed |
| **Decision Total Cost / Mean Latency** | `$0.1688` / `2.31s` | `$0.1393` / `1.91s` | `$0.0920` / `1.61s` | **`$0.0432` / `1.00s`** | **Cost `-74.4%`, latency halved** |
| **Hardware Capture Latency / Frame** | `1,500–2,400 ms` (`31%` share) | **`15.4 ms` (`0.49%` share)** | `~15 ms` | `~15 ms` | **~`100×` faster capture** |

### A Striking Natural A/B Experiment: Lightweight Models Aren't Actually Dumb
In Round 1's audit, the L2 lightweight executor (`flash_lite`) looked dismal: only a `12.2%` pass rate across `49` script runs, even fabricating prices out of thin air. Digging into raw logs uncovered a hilarious truth—the model wasn't weak, it had been blindfolded: **the host saved MCP screenshots to local file paths, and L2's prompt omitted a single instruction ("use `read_file` to inspect returned image paths"), causing it to view `0 / 82` (`0%`) returned screenshots across `3` tasks and fly completely blind!**

In Round 2, we added that one environment note to `operator` only (deliberately leaving `explorer` untouched as a control), triggering an instant night-and-day turnaround:
- `operator` image inspection surged from `0/82` (`0%`) to **`26/30` (`86.7%`)**, script pass rate jumped **`6.2×`** (`12.2% → 80.0%`), reasoning wall time actually dropped **`-45.2%`**, and it finished independently with zero hallucinations;
- Meanwhile, unmodified `explorer` remained **`0/22` completely blind**—a textbook natural A/B causal validation.

---

## 3. Extreme Stress Test & Step-Speed Ledger: `626` Steps at `94.3%` Image Savings vs. `10`-Task Official Demo Suite

Once hardened, we ran two ultimate real-device validations along complementary dimensions:

### 1. `34`-Product Vitamin D Long-Horizon Stress Test in a Major E-Commerce App (`60.9` Minutes)
Task specification: filter a 2-column waterfall feed, visit at least `30` distinct product detail pages, scroll to locate nutrition facts and ingredient lists, compute exact true unit price per `1000 IU`, and deliver a purchase recommendation weighing both price and ingredient purity.

- **Scale & Outcome**: Deduplicated and collected **`34` distinct products** in **`60.9` minutes**, running `23` `run_script` blocks across **`626` real-device actions** (averaging **`27.2` steps/script**, peaking at `40` steps in a single script), capturing `1,301` frames, and persisting `48` structured records live via `emit()` (including `13` graceful pauses on per-script wall-clock budgets with `100%` lossless continuation via `emit()`).
- **Extreme Visual Compression**: The L3 flagship orchestrator actually viewed only **`36` images total (averaging `1.06` images/product)**—compared to `627` frames for a frame-by-frame baseline, skipping **`591` images (`94.3%` image reduction, `17.4×` compression!)**.
- **Total Cost**: `662/672` lightweight Decision calls totaled just **`$0.28155`** (spending just **`$0.00048`** per flagship vision frame saved).
- **Valuable Byproduct**: Near the end, the orchestrator bulk-inspected `29` images (`80.6%` of total views) to double-check tiny English ingredient labels in promotional posters and multi-SKU bait pricing—leading us to uncover and ship a "3-tier zero-duplication prompt architecture" that surfaced previously buried image-picking and visual-QA primitives.

### 2. `10`-Task Official/System App Demo Suite & Real Step-Speed Ledger
To produce zero-privacy, zero-location-permission, publicly reproducible demo footage, we ran `10` end-to-end tasks on Pixel 8a across official/system apps (Google Calculator, Files by Google, Android Settings, Chrome, Google Play, Google Translate, Google Clock, and YouTube) and recorded `10` standalone `show_touches=1` demo clips:

- **`10/10` completed**, `324` real-device actions with the main orchestrator viewing only **`81` images (`0` duplicates, `75.0%` image savings, peaking at `88.2%` on a single task)**, `295/295` Decision calls `100%` successful, total cost just **`$0.03956`**.
- **End-to-End Step-Speed Breakdown**:
  - **Short-to-medium horizon (`10` official tasks)**: **`7.45 s/step`** end-to-end—`49%` (`3.66 s/step`) main-model thinking, **`3.79 s/step` pure phone execution** (Decision API represents just `10.6%`, averaging `974ms/call`; the remainder is page-transition animation waits and slow-stitch scrolling). Burst key-tap workloads (Google Calculator `52` steps) hit **`1.39 s/step`** pure execution.
  - **Ultra-long horizon (`34` products, `626` steps)**: As script batch length rises to `27` steps, main-model thinking amortizes down to **`19%`** (`1.12 s/step`), accelerating overall end-to-end throughput to **`5.84 s/step`**.
