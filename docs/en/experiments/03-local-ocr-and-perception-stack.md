# Experiment 03 · Complete Low-Cost Local Perception Stack: OCR Ablations, Lossless Long Screenshots & Universal Card Extraction

> **Language**: **English** | [简体中文](../../zh-CN/experiments/03-local-ocr-and-perception-stack.md)

> **Core Thesis**: Having a flagship LLM inspect full-screen screenshots is both slow and expensive, yet `80%` of actionable information on mobile UIs is simply **"text + layout structure."** Closing the entire perception and data-collection pipeline inside the local sandbox—via **zero-cost local OCR + pure-pixel lossless long screenshots + ultra-lightweight decision clustering**—liberates the main model from manual screen-reading drudgery so it can operate strictly as the strategic brain.

---

## 1. Local OCR Under Low-Res UVC Capture Cards (`13` Ablations + RSS Memory Anatomy)

Moving to a `15ms` HDMI UVC capture card accelerated screenshots by **`100×`** over wireless ADB (`1.5–2.4s`), but immediately exposed a physical constraint: mainstream 1080p capture cards max out at landscape `1920×1080`, forcing a `1080×2400` portrait phone down by `0.45×` into an active canvas of just **`486×1080` (`20.25%` of native pixel area)**.

Empirical testing showed flagship LLMs and Decision models barely noticed the drop, yet macOS's default `Apple Vision OCR` began mangling tiny fonts, decimal points, and inverted-color promo badges (swallowing dots in `192.168.1.1`, "autocorrecting" `1.14 GB` into `114 GB`, misreading `80%` as `80x`).

We collected **`6` representative worst-case real-device UVC failure screenshots × `14` strict hard items** (prices, decimal points, IP/MAC addresses, translucent overlays, `10px` inverted badges, dense review copy), and systematically ran **`13` parameter/preprocessing ablations plus RapidOCR engine & memory (RSS) profiling**:

| Engine & Preprocessing Config | `14` Hard Items Hit | Preprocess Time | OCR Latency / Frame | Idle RAM | Peak RAM (RSS) | Key Takeaway |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| Apple Vision raw frame (baseline) | `0 / 14` | `0 ms` | `193 ms` | `0 MB` | `~106 MB` | Raw small text & punctuation fail completely |
| Apple Vision param tuning only (`Rev3`/`minH=0`/`lc=False`/new API) | **`0 / 14`** | `0 ms` | `193–263 ms` | `0 MB` | `~106 MB` | **Zero improvement without upscaling the raw image** |
| Apple Vision + `2× Lanczos4` | `4 / 14` | `2.4 ms` | `219 ms` | `0 MB` | `~106 MB` | Negative-lobe ringing swallows `1px` decimal points in IPs |
| Apple Vision + `2× Lanczos4 + LAB CLAHE + USM` | **`3 / 14 ↓`** | `9.7 ms` | `280 ms` | `0 MB` | `~106 MB` | **Classic anti-optimization!** Induces white halos & gray haze on sharp UI text |
| **🥈 Apple Vision + pure `2× Bicubic`** | **`6 / 14`** | **`1.2 ms`** | **`223 ms`** | **`0 MB`** | **`106 MB`** | **`100%` recovery on all `6` business-critical data misreads** |
| RapidOCR `PP-OCRv4_mobile` raw | `8 / 14` | `0 ms` | `594 ms` | — | — | Outperforms tuned Apple Vision even on raw frames |
| RapidOCR `PP-OCRv5_mobile` + **macOS CoreML** | `10 / 14` | `0 ms` | **`3,004 ms`** | — | — | **Major pitfall: variable-width text crops trigger repeated CoreML recompilation—`5×` slower!** |
| **🥇 RapidOCR `PP-OCRv5_mobile + 2× Bicubic` (CPU 8T)** | **`11 / 14`** | `1.2 ms` | **`655 ms`** | `~834 MB` | **`1,151 MB`** | **Matches `165MB` server-model accuracy at `6.4×` speed; yet a `20MB` model peaks at `1.15GB` RAM!** |

### Three Popular Engineering Myths Debunked in One Sweep
1. **Myth 1: "CLAHE contrast enhancement + USM sharpening always improve OCR"** → Works on low-contrast photographed paper documents, yet actively degrades high-contrast digital UI screenshots (`4/14 → 3/14`, pushing mean confidence to an overall low of `0.479`). Plain **`2× Bicubic` (no negative-lobe ringing)** preserves `1px` decimal dots cleanly.
2. **Myth 2: "Detect blurry frames with Laplacian variance `< 100` to trigger a 2nd-stage fallback"** → All `6` low-res UVC screenshots registered Laplacian variances of **`2,107 – 6,564`** (because `0.45×` downsampling introduces sharp aliasing edges), rendering it useless as a blur metric. The proper signal is per-box OCR low-confidence `[low_conf]` flagging.
3. **Myth 3: "Enabling CoreML on Apple Silicon always speeds up ONNX"** → Text recognition crops vary dynamically in width, causing CoreML to repeatedly recompile its execution graph and tanking latency to `3,004ms` (vs. `655ms` on 8-thread CPU—nearly `5×` faster!).

### Production Design: Pluggable Backends + 60-Second Lazy Subprocess
- A `20.5MB`-on-disk `PP-OCRv5_mobile` model spikes to **`1.15 GB` RAM** on `2×` upscaled images—poor economics to keep resident inside the main MCP server.
- We architected `ocr_engine.py` around a **pluggable `OcrBackend` interface** (`vision` / `hybrid` / `rapidocr` one-switch selection, defaulting to zero-idle-RAM `vision 2× Bicubic`), isolating RapidOCR inside a standalone worker subprocess `_rapidocr_worker.py` that **exits automatically after `60s` idle, returning the full ~`1GB` cleanly to the OS**—combining peak accuracy with zero idle footprint.
- We also eliminated two subtle production OCR pitfalls: ① never apply fuzzy deduplication inside a **single frame** in `ocr_text` (otherwise adjacent dates on the same screen like `2026-10-01` and `2026-10-05` get merged and dropped); ② `exact_text` tap matching strips `1–2` spurious prefix characters hallucinated from dark line-art icons (e.g., `'Q Search settings'`, `'©Privacy'`), sharply cutting unnecessary cloud visual grounding calls.

---

## 2. Three Evolutions of Pure-NumPy 8-Strip Lossless Long Screenshots (`longshot`)

Dumping raw single frames of a long detail page into the orchestrator quickly explodes vision tokens, while heavy CV keypoint stitchers are slow and brittle on repetitive UI grids. We engineered a zero-CV-dependency **8-vertical-strip pure-NumPy lossless vertical stitcher (`stitch.py`)**, hardened through three real-device evolutions:

1. **Evolution 1: Sticky Bar Detection `min` → `median` + `slow_stitch` Swipe (`159–354ms`)**
   - Default fling swipes leave zero inter-frame overlap (`11/11` broken seams). Switching to `speed="slow_stitch"` (constant-velocity drag with no fling inertia, yielding natural `12%–18%` frame overlap) and upgrading sticky header/footer detection from per-pixel `min` to multi-frame `median` produced seamless `5,300–7,700px` stitched pages in `159–354ms`.
2. **Evolution 2: Immunity to Floating Livestream Widgets & Scrolling Banners via Cross-Strip `median` + Row-Wise `85%` Trimmed Mean**
   - E-commerce detail pages often float a live-video picture-in-picture box along the right edge and scrolling promo banners at the bottom, shattering standard row-mean matching and collapsing overlaps to `[0, 0, 0]`. Switching to **median across `8` vertical strips + row-wise `85%` trimmed mean** provides complete immunity as long as floating overlays cover less than half the screen width—instantly recovering real-device captures from `[0, 0, 0]` to **`[861, 868, 868]px` zero-seam alignment**.
3. **Evolution 3: Adaptive Dynamic Browser Chrome Bars + Per-Frame OCR Against DBNet Aspect Distortion**
   - Mobile browsers like Chrome auto-hide the top bar while scrolling down and reveal it on slight upward nudges, causing normal alignment to fail (`overlap == 0`) → added an automatic `18%` dynamic top/bottom margin-trim retry.
   - Feeding a `486×4688` tall stitched canvas straight into RapidOCR hit DBNet's default `max_side_len=2000`, crushing width down to `207×2000` gibberish → `ocr_text(shot)` and `distill(shot, topic)` now automatically expand `LongshotProxy.frames` to run OCR per original frame with cross-boundary dedup (with `1200px+120px` overlapping tile slicing as single-image fallback).

---

## 3. From Idea to Production: App-Agnostic Universal Card Extractor (`extract_items`)

In feed and list data collection, the most common friction point is that **OCR returns dozens of fragmented text boxes (a 2-line title, 3 badges, a price, a sales count)—if a layout-agnostic card extractor could cluster fragments from the same card into structured records with tap coordinates and automatic cross-scroll deduplication, high-level scripting would become dramatically cleaner.**

Leaning fully into the ultra-low cost of Decision models, we refused to hardcode per-app layout rules: **pass the screenshot together with numbered OCR boxes to the Decision model for grouping, then derive each card's pixel bounding box and tap point—one algorithm covering every app!**

We benchmarked three algorithmic iterations across **`6` radically different real-app layouts** (2-column waterfall feed `47` boxes, dark noisy single-column `58` boxes, 2-column secondhand marketplace `35` boxes, 2-column e-commerce feed `37` boxes, social post + replies `39` boxes, system settings `16` boxes):

| Iteration | Grouping Mechanism | Typical Latency | Measured Behavior & Trade-offs |
| :--- | :--- | :---: | :--- |
| **Approach A (Direct ID Assignment)** | Query `Card 1..12` per box in parallel | `~4s` (spikes to `63s`) | **ID drift**: independent parallel queries split single cards or merge adjacent ones |
| **Approach B-v1 (Monolithic Pairwise Adjacency)** | Pack `110–210` adjacent binary edge queries in 1 request + Union-Find | `19.8s – 59.6s` | Highly accurate clustering, but `200` queries in one request causes severe tail latency |
| **🥇 Approach B-v3 (Chunked Concurrent Binary Edges + Union-Find)** | **Parallel batches of `≤55` pure binary queries + post-cluster `edge_clipped` top/bottom tagging** | **`1.87s – 3.71s` (`16×` faster!)** | **`6/6` 2-column cards seamless, `8/8` settings title+subtitle exact, `2/2` social threads w/ nested images spotless, `0/40` false positives on dark-page top noise!** |

Single-screen cost is only **`$0.00032 ~ $0.00195`**. Reusing the stitcher's **`8`-strip inter-frame shift `dy`** powers global Y-interval overlap deduplication (`ItemDeduper`), while binding every returned `ItemProxy.xy` to its source frame ID immediately blocks stale cross-page taps after scrolling.

Braiding **pluggable local OCR + `8`-strip lossless long screenshots + Union-Find universal card extraction + `1`-shot `distill` verbatim synthesis** into a unified stack is what enables Toco to slash flagship orchestrator screenshot views by over `90%` on long-horizon information-gathering tasks.
