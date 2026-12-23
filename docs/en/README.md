# Toco Technical Documentation & Experiment Notes

> **Language**: **English** | [简体中文](../zh-CN/README.md)

← Back to [Project Overview (README)](../../README.md)

This directory compiles the deployment guide, system architecture, quantitative experiments, External USB Touchscreen hardware engineering, and real-device field notes produced while building Toco and running long-horizon tasks on a physical Pixel 8a. Every experiment explicitly reports its sample size and boundary conditions.

---

## Recommended Reading Paths

- **Fastest Way to Get Running (Including AI-Assisted Setup)**:
  1. [Full Deployment & AI-Assisted Setup Guide](setup-guide.md)
- **Have Only 3 Minutes? (Grasp the Core Innovations Fast)**:
  1. [01 · Architecture Overview](01-architecture-overview.md)
  2. [03 · Design Philosophy, Weak-Model Litmus Testing & Emergence](03-design-philosophy-and-emergence.md)
- **Focused on Agent Harness / Tooling & LLM Collaboration**:
  1. [02 · System Architecture & Atomic Primitives Deep Dive](02-architecture-and-primitives.md)
  2. [Lightweight Decision Model Profiling & Tuning Notes](experiments/02-decision-model-insights.md)
  3. [Zero-Cost Local Perception Stack (OCR / Long Screenshots / Universal Card Extraction)](experiments/03-local-ocr-and-perception-stack.md)
- **Focused on Pure-Vision Grounding & Real-Device Reliability**:
  1. [Visual Grounding Architecture & Cross-Vendor Benchmarks (Generative Direct Output & 3-Gen 0-Token Decision)](experiments/01-visual-grounding-evolution.md)
  2. [17ms Pre-Tap Local Drift Guard & 626-Step Long-Horizon Validation](experiments/04-pre-tap-roi-and-long-horizon.md)
  3. [Real-Device System-Level Pitfalls](field-notes/real-device-pitfalls.md)
- **Focused on Zero-ADB External USB Touchscreen Hardware**:
  1. [External USB Touchscreen Full Stack & Touch-Only CJK Input](zero-adb-hardware/01-external-touchscreen-and-input.md)
  2. [ESP32-S3 Dual-Target Peripheral Firmware & Bring-Up Guide](zero-adb-hardware/02-esp32-s3-firmware-guide.md)

---

## Full Topic Index (12 Technical Notes)

### I. Deployment & Quick Start
1. [setup-guide.md](setup-guide.md) — **Full Deployment & AI-Assisted Setup Guide**: Verified stack (Antigravity + Pixel + Gboard), phone-side prerequisites, dual Pure-ADB / External USB Touchscreen modes, local OCR, free Google AI Studio key & privacy guardrails, plus the automated AI-Assisted Setup Checklist.

### II. Architecture & Design Philosophy
2. [01-architecture-overview.md](01-architecture-overview.md) — **Toco in 3 Minutes**: From frame-by-frame tapping to Free-Form Python Scripting + lightweight decision orchestration, Mermaid system diagram, and empirical image-reduction benchmarks.
3. [02-architecture-and-primitives.md](02-architecture-and-primitives.md) — **Architecture & Atomic Primitives Deep Dive**: Isolated Python sandbox, 4 orthogonal primitive groups, `extract_items` / `distill` / `longshot` design details, piggyback guardrails, Directory Roadbooks (with user tips pinned at the top for zero-screenshot scripting), Glass-Box Macros, and Small–Large Model Supervision.
4. [03-design-philosophy-and-emergence.md](03-design-philosophy-and-emergence.md) — **Design Philosophy & Emergent Orchestration**: Nailing near-zero-blindspot fallback before cutting cost, dropping outdated assumptions as models improve, using legacy weak models as an API ergonomics litmus test, retiring Worker/FSM designs in favor of Python, and 3 emergent real-device orchestration case studies.

### III. Core Experiments (`experiments/`)
5. [experiments/01-visual-grounding-evolution.md](experiments/01-visual-grounding-evolution.md) — **Visual Grounding Architecture & Cross-Vendor Benchmarks**: 1,000-item automated dataset labeling, generative direct-output bake-off (`gpt-6-luna` `detail="original"` native pixels `3.7/1000`, `gemini-3.5-flash-lite` real apps `92.2%` with XML annotation audit notes), offline evaluation of local 500M–4B grounding models, and 3 generations of 0-Token decision-model grounding (progressive zoom blind test `98.92%` / 21-color study & slot-aligned 7-color dual-image SoM `28/28 = 100%` / raw-image `50×50` `100%`).
6. [experiments/02-decision-model-insights.md](experiments/02-decision-model-insights.md) — **Lightweight Decision Model Profiling & Tuning Notes**: `A0–A4` description ablations, the non-CoT "2-image golden ceiling", `0.0066%` (`0.66‱`) boundary-straddling vote-splitting & area-field MRI, center-circle deadlock, `"uncertain"` 3-class `0/250` collapse, 1D phantom intersection cells, OpenAI `/v1/decisions` 0-based slot collision (`8.3% → 100%`), the no-negation-parentheses iron law, three-part intent formatting, 35-item logic ceiling, and zero-friction piggyback sentinels.
7. [experiments/03-local-ocr-and-perception-stack.md](experiments/03-local-ocr-and-perception-stack.md) — **Complete Low-Cost Local Perception Stack**: 13-group local OCR ablations on low-res UVC `486×1080` feeds (debunking CLAHE / Laplacian / CoreML myths), `1.15GB` RAM 60s lazy reclamation, 8-strip lossless vertical long screenshots, and feed-distillation-inspired universal Union-Find card extraction `extract_items` (`16×` speedup).
8. [experiments/04-pre-tap-roi-and-long-horizon.md](experiments/04-pre-tap-roi-and-long-horizon.md) — **Real-Device Robustness & Long-Horizon Compression Proof**: 17ms Pre-Tap Local Drift Guard (11/11 intercepted, 0/1,000 false positives), 4-round 80-task real-device evolution (`-58%` runtime, `-74%` cost, `6.2×` L2 coordinate unlocking), 626-step `94.3%` image-reduction stress test, and step-level latency ledger.

### IV. Zero-ADB External USB Touchscreen (`zero-adb-hardware/`)
9. [zero-adb-hardware/01-external-touchscreen-and-input.md](zero-adb-hardware/01-external-touchscreen-and-input.md) — **External USB Touchscreen & Touch-Only CJK Input**: Standard USB HID touchscreen + UVC 15ms capture + letterbox 3-coordinate-space mapping + pure USB `HID 0x83` idempotent screen wake + 66-trial clock-drift-free clipboard refresh benchmark (suggestion chip `117ms` vs history panel `876ms`) and unified touch-only input API.
10. [zero-adb-hardware/02-esp32-s3-firmware-guide.md](zero-adb-hardware/02-esp32-s3-firmware-guide.md) — **ESP32-S3 Dual-Target USB HID Firmware & Bring-Up (`v0.3.0`)**: Klipper host–MCU split, dual-core isolation, single-firmware NVS dual profiles (Android touch + consumer control `0x4001` / iOS 3-interface keyboard+mouse `0x4002`), two-tier sleep/wake, and 11 real hardware pitfalls.

### V. Real-Device Field Notes (`field-notes/`)
11. [field-notes/real-device-pitfalls.md](field-notes/real-device-pitfalls.md) — **System-Level Real-Device GUI Automation Pitfalls**: 12+ recurring physical and OS-level traps, the true ecological niche for small-model subagents once the main model masters scripting, and the out-of-process 100× briefing compressor.

### VI. Benchmark Evaluation Notes (`benchmarks/`)
12. [benchmarks/androidworld.md](benchmarks/androidworld.md) & [benchmarks/mobileworld.md](benchmarks/mobileworld.md) — **AndroidWorld & MobileWorld Evaluation Framework** (including MobileWorld pure-vision source verification and environment pitfalls; final scores pending full runs).
