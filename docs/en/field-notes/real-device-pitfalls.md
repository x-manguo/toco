# Real-Device Field Notes: System-Level Pitfalls (Interaction, Perception & Multi-Agent Orchestration)

> **Language**: **English** | [简体中文](../../zh-CN/field-notes/real-device-pitfalls.md)

> This note deliberately leaves out trivial typos and local coding bugs. It focuses strictly on the **recurring physical and system-level traps in real-device Android GUI automation** that every Mobile Agent team eventually runs into—along with the general-purpose fixes we verified in production.

---

## 1. Dynamic UI & Visual Timing Traps

### 1. 18-Second Stale Frame Reuse + Top Banner Collapse Drift
- **Symptom**: After the main model spent over a dozen seconds reasoning and emitted a `run_script`, the runtime tried to save one screenshot by reusing the pre-reasoning cached frame to ground the first step. That stale frame happened to show a temporary promotional banner pushing the search bar down to `y=132`. On the live device, the banner had already retracted, bouncing the search bar back up to `y=78` while shifting the lower menu bar into `y=132`. Grounding was 100% accurate on the stale image—and tapped dead-center on the wrong button on the real phone!
- **General Fix (Pre-Grounding + Pre-Tap Dual Guard)**: (1) **Pre-grounding freshness gate**: whenever dynamic grounding via `intent` or `exact_text` runs, if the cached frame is `> 0.8s` old or predates the current script, unconditionally spend 15ms to grab a fresh live frame (retaining the prior frame's coordinate system only for explicit `xy` coordinates the main model read off its just-viewed image). (2) **Pre-tap anti-drift guard**: because Decision Model grounding itself takes `~1.1s`, we run a **17ms local ROI correlation sentinel** immediately before the finger touches down (see [Experiment 04](../experiments/04-pre-tap-roi-and-long-horizon.md)). If the target button's patch shifts, gets occluded by a popup, or snaps back during that 1-second window, the sentinel intercepts the tap and re-grounds on the live frame—achieving 100% bad-tap interception with 0 false positives.

### 2. Centered Input Dialog Launches → Soft Keyboard Pushes It Up 0.3s Later
- **Symptom**: Tapping a field row on a settings page opens an input dialog centered on screen; `~0.3s` later, the soft keyboard slides up from the bottom and pushes the entire dialog upward by nearly 200px. If a script grounds the text field the instant the dialog appears and taps it, the dialog has already shifted up by touch-down—landing on the dimmed backdrop outside and dismissing the dialog!
- **General Fix**: Give taps that open input dialogs an explicit `wait="navigate"` so the keyboard finishes shifting the layout. Once an input box is auto-focused and the keyboard is already open, call `type_text(text)` directly without a redundant targeting tap.

### 3. `FLAG_SECURE` Solid-Black Screen vs. Solid-White Loading Screen `dHash` Collision
- **Symptom**: Our watchdog uses perceptual hashing (`dHash`) to detect whether the agent is stuck in a visual loop. On real hardware, a privacy screen with `FLAG_SECURE` captured as solid black (mean luminance `0.4`), immediately followed by a solid-white loading screen (mean luminance `240.4`). Because both frames have near-zero horizontal gradients everywhere, **their `dHash` Hamming distance was `2 <= 2`—causing the watchdog to falsely declare a "frozen same-page loop" and halt execution!**
- **General Fix**: Flat black/white frames inherently defeat gradient hashes. Visual loop detection must incorporate luminance mean/variance, and the rare borderline frames flagged locally as "unchanged / looped" (only ~12 triggers across 20 tasks, total cost `< $0.004`) should be routed to the Decision Model for a quick semantic verification.

### 4. Dark-Mode "Isoluminant Color Highlight" Defeating Grayscale Frame Diff
- **Symptom**: Tapping a filter chip inside a dark-mode drawer changed its background from dark gray `#262626` to dark crimson `#461d21`—instantly obvious to human eyes—yet after `wait_settle` converted both frames to grayscale, their luminance was nearly identical. The pixel diff registered just `0.002`, tricking the watchdog into reporting "tap had no effect; screen static"!
- **General Fix**: Replace grayscale diffing with **RGB per-channel max delta (`max_channel_delta > 16`) combined with local spatial tile peaks**. On the exact same case, the change signal jumped from `0.002` to `27%–39.5%`.

### 5. Half-Occluded Edge Items Tearing the `see()` vs. `tap()` Contract
- **Symptom**: While scrolling the app drawer for a target app, the icon landed right on the bottom edge (`y ≈ 980`, clipped against the navigation bar) with only its top half visible. `see("Files")` inside the loop honestly returned `True` and broke out of scrolling, after which `tap()` refused to click due to bottom-bar safety guards and strict visibility checks—causing a deadlock.
- **General Fix (Keep Primitives Pure)**: **Never silently warp `see()` semantics in the core framework to paper over a single edge case.** Keep `see()` faithful to what is visually present, and state the full visual precondition explicitly in glass-box macros (such as `macros.open_app`) and prompts—e.g., *"the icon and label are completely visible and not clipped by the bottom navigation bar."*

### 6. Delete Fade-Out Animation `> 0.45s` Triggering Accidental Double-Deletion
- **Symptom**: After confirming deletion in a notes app, the item's fade-out animation lasted longer than `0.45s`. The post-action screenshot captured after the default settle window matched the pre-delete screenshot with a 100% identical SHA256 hash. Thinking the tap missed, the model prepared to tap Delete again—risking permanently deleting the next real user note sliding up into that slot!
- **General Fix**: Always pair irreversible destructive writes with an explicit `wait="navigate"` settle window plus before/after frame convergence checks.

---

## 2. Subtle Pitfalls in OCR, Grounding & Networking

### 7. Bimodal / Wide-Bar Widgets Rejected by `0.40×0.40` Local Zoom Refinement
- **Symptom**: In one 20-task benchmark round, **46.2% (6/13)** of all grounding failures stemmed from a single mechanism: coarse grounding had already locked onto the target with `exist=0.95–0.99`, but when facing bimodal duplicate labels (e.g., query text in the search bar plus the top search result right below it) or full-width horizontal bars, a fixed `0.40×0.40` zoom crop sliced away crucial surrounding context—causing the refinement pass to falsely reject with `r_exist < 0.50` (`NOT_ON_PAGE`)!
- **General Fix**: Detect 1D bimodal probability peaks and wide-bar aspect ratios; when Pass 1 rejects, automatically fall back to a **full-width horizontal strip crop re-check**. In a subsequent 626-step long-horizon stress test, false rejections of this class dropped to zero.

### 8. Ultra-Tall Stitched Screenshots Hitting OCR Detector Max-Side Cap (`486×4688 → 207×2000`)
- **Symptom**: Feeding a stitched `486×4688` `longshot` image directly into RapidOCR caused DBNet's default `max_side_len=2000` to downscale it proportionally to **`207×2000`**—shrinking glyph height to 3–4px and turning clean 99%-accurate English text into gibberish.
- **General Fix**: `ocr_text(shot)` iterates directly over `LongshotProxy.frames` frame by frame and deduplicates across stitch seams; standalone ultra-tall images entering the OCR worker are automatically tiled into `1200px` chunks with `120px` overlap before merging coordinates.

### 9. Inverted Self-Healing Sequence in the LAN Clipboard Bridge
- **Symptom**: After a phone reboot, the LAN clipboard bridge service had not auto-started. Legacy code tapped to focus the text box, captured the baseline frame, verified the soft keyboard was open, and **only then** called `set_clipboard()`—discovering the connection was down. Auto-recovery launched `BridgeActivity` and pressed `BACK`, which immediately collapsed the soft keyboard or even dismissed the active modal dialog!
- **General Fix**: Any operation relying on the clipboard bridge must complete liveness probing and self-healing **before** focusing the target input field.

### 10. Idle HTTP Keep-Alive Disconnects Causing `91.4%` of Slow Queries
- **Symptom**: Auditing 295 Decision API calls revealed that **32 out of 35 slow queries (`> 1.5s`, i.e., `91.4%`)** were specifically the *first* call of each `run_script` (`gap < 15s` averaged `855ms`, while `gap > 15s` after main-model thinking spiked to `1,721ms`). The culprit: reused `HTTPSConnection` sockets were silently closed by the server during thinking gaps, throwing `RemoteDisconnected`, which the client mistook for server overload and needlessly slept `1.15–1.65s` in retry backoff!
- **General Fix**: Proactively recycle pooled connections idle for `> 10s` (a fresh TLS handshake takes only `~150ms`), and retry first-hit disconnects immediately with 0ms delay without double-charging the rate-limiter token bucket. Since the Decision API is stateless HTTPS REST (no WebSocket), rapid in-script bursts (`< 10s`) naturally reuse Keep-Alive, while proactive idle recycling stays cleaner than background heartbeat threads with zero wasted probe traffic.

### 11. Should Roadbooks Store Hardcoded Coordinates? (Boundaries of the 17ms ROI Sentinel)
- **Analysis & Verdict**: We evaluated whether our 17ms pre-tap local ROI sentinel meant we could safely cache fixed widget coordinates inside Roadbooks for reuse. The answer is **no—poor ROI and high fragility**. The 17ms sentinel compares *the frame just grounded vs. the live frame 1 second later at touch-down*; it is not cross-day template matching. If a UI redesign shifts a button tomorrow, both frames reflect today's layout (`NCC = 1.00`), so the sentinel passes at 100% and lets the tap land blindly on the wrong target. Given our `$0` local OCR + ultra-cheap Decision Model + immediate `xy` from frames the main model just inspected, dynamic grounding is already fast and resilient—there is zero reason to burden Roadbooks with brittle coordinates that break across resolutions and app updates. Roadbook specs therefore strictly forbid raw coordinates.

---

## 3. Multi-Agent Evolution: When Scripts Work This Well, Where Do L2 Subagents Actually Belong?

Early on, we built a full L3 Orchestrator ↔ L2 Lightweight Worker (`flash_lite`) supervision framework—including a zero-dependency out-of-process Python **`transcript.jsonl` brief compressor**:
- Across 8 real subagent logs, parsing took just **`3.3–10.5 ms`**. Physically stripping private `thinking` traces compressed trajectories of up to `164,071 tok` down to `636 tok` objective briefs (**`33.6× – 289.7×` compression**), paired with a 3-line subjective handover card so L3 could take over instantly.

Yet during our later 10-task official/system app benchmark, a striking architectural signal emerged: **L3 voluntarily delegated to L2 `0 / 10` times—it didn't even consider delegating inside its reasoning trace!**

The reason is pragmatic: **once `L3 Python scripts + $0 OCR + $0.0001 Decision Model` became sufficiently ergonomic, writing a 15–25 step script was faster, cheaper, and less error-prone than opening a supervision lock, writing a dispatch brief, waiting for L2 cold start, and reviewing a collage checkpoint.**

We therefore converged on a pragmatic, non-dogmatic division of labor—refusing to force multi-agent handoffs for their own sake:
- **All well-defined or semi-structured short-, medium-, and long-horizon tasks**: Executed directly by L3 via `run_script` + the Decision Model closed loop.
- **L2 / read-only Explorer subagents remain reserved for two genuinely high-value niches**: (1) read-only exploration and Roadbook authoring for completely unfamiliar, high-uncertainty apps inside an isolated context; and (2) parallel divide-and-conquer exploration branches in massive tasks where isolating intermediate context protects the main conversation window.
