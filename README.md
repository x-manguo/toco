<p align="right"><strong>English</strong> · <a href="README.zh-CN.md">简体中文</a></p>

# Toco — Pure-Vision, Touch-Only Mobile Agent Orchestrated with Lightweight Decision Models

> **Let the LLM write Python scripts to drive a real phone in batches—offloading high-frequency interactions to zero-cost local OCR and an ultra-lightweight vision decision model to cut main-model image turns by 75%–94%.**

[![Pure Vision & Touch](https://img.shields.io/badge/Interface-Pure%20Vision%20%26%20Touch-0D9488?style=flat-square)](docs/en/zero-adb-hardware/01-external-touchscreen-and-input.md)
[![Zero XML](https://img.shields.io/badge/A11y%20Tree-Zero%20Dependency-2563EB?style=flat-square)](docs/en/01-architecture-overview.md)
[![Python Sandbox](https://img.shields.io/badge/Orchestration-Python%20Script%20%2B%20Decision-1D4ED8?style=flat-square)](docs/en/02-architecture-and-primitives.md)
[![Docs](https://img.shields.io/badge/Docs-13%20Technical%20Notes-475569?style=flat-square)](docs/en/README.md)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache%202.0-0F766E?style=flat-square)](LICENSE)

---

<div align="center">
  <img src="docs/assets/demo_hero_en.webp" alt="Toco 2-column real-device demo: Pixel 8a pure-touch scientific calculator execution synchronized with sandbox step stream (52 actions, 9 LLM images)" width="920" />
  <br />
  <sub><b>Google Calculator · 52 physical pure-touch actions · 9 main-LLM images (-83%) · 1.39s/action pure execution (1× real-time, thinking pauses trimmed)</b></sub>
  <br /><br />
  <h3><a href="https://toco-showcase.pages.dev/?lang=en">▶ Launch Interactive 3-Pane Live Demo (Video · Step Stream · Full Python Scripts) ↗</a></h3>
</div>

---

## Benchmarks

| Benchmark | Task Scale | Perception & Interface Constraints | Success Rate | Efficiency & Vision Metrics | Evaluation Notes |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **AndroidWorld** | 116 Tasks | 100% Pure Vision · Zero XML · Touch-Only | `TBD` *(In Progress)* | `TBD` | [Read Evaluation Notes →](docs/en/benchmarks/androidworld.md) |
| **MobileWorld** | Full Suite | 100% Pure Vision · Zero XML · Touch-Only | `TBD` *(In Progress)* | `TBD` | [Read Evaluation Notes →](benchmarks/mobileworld/README.md) |

> Note: Official scores for both public benchmarks will be reported in full once end-to-end evaluation completes. Click the links on the right to inspect the environment constraints, pure-vision source verification notes, and metric definitions.

---

## Core Highlights

- **100% Pure Vision — Zero ADB via an External USB Touchscreen**: Zero dependency on accessibility trees (XML) or OS debugging channels. Run zero-hardware over standard ADB, or plug directly into the phone as a physical peripheral via our custom **ESP32-S3 standard USB HID multi-touchscreen (200Hz) + UVC 15ms capture card + LAN clipboard-chip touch-only text input** (supporting CJK, emoji, multiline, and URLs). [→ External USB Touchscreen Deep Dive](docs/en/zero-adb-hardware/01-external-touchscreen-and-input.md)
- **0-Token Lightweight Decision Model + Free-Form Python Scripting**: Instead of tapping once per screenshot, the main model writes readable Python scripts to execute multi-step device flows in batches. Zero-cost local OCR and an ultra-cheap lightweight vision decision model handle high-frequency grounding, universal card extraction, list filtering, and piggyback popup/safety guards. [→ Architecture & Primitives](docs/en/02-architecture-and-primitives.md)
- **Extreme Visual Compression & Predictable Speed**:
  - 10-task official/system apps suite: **324 physical device actions with only 81 images sent to the main model (75.0% fewer images)**, total lightweight decision spend just `$0.0396`, and sequential keypad execution as fast as `1.39s/step`.
  - 60.9-minute, 34-product deep research run on a major e-commerce app: **626 physical device actions with only 36 images inspected by the main model (94.3% fewer images, 17.4× visual input compression)**, total lightweight decision spend just `$0.28`. [→ Real-Device Empirical Results](docs/en/experiments/04-pre-tap-roi-and-long-horizon.md)
- **Glass-Box Macros + Directory Roadbooks + Small–Large Model Supervision**: Directory Roadbooks pin user preferences at the top so the model can **author scripts without seeing a single screenshot**; common flow macros expose their full source code—callable in one line to save tokens or forked inline on the fly; **built-in Small–Large Model Supervision** pairs fast, low-cost small models with step budgets, loop watchdogs, and 6/9-panel grid inspections by the main model to cut cost without sacrificing reliability; layered with a **17ms Pre-Tap Local Drift Guard** (11/11 intercepted, 0/1,000 false positives) that halts and hands back control in milliseconds on unexpected UI shifts. [→ Design Philosophy & Emergence](docs/en/03-design-philosophy-and-emergence.md)

---

## Why Not Frame-by-Frame Tapping?

| Dimension | Traditional Frame-by-Frame GUI Agent | Toco (Free-Form Python Scripting + Decision Model) |
| :--- | :--- | :--- |
| **Main-Model Image Rate** | At least 1 full-screen screenshot per single action | Dispatches multi-step scripts; inspects only key evidence frames (**75%–94% fewer images**) |
| **Long-Horizon Memory** | Context window floods with dozens or hundreds of stale screenshots | Native loops, variables, deduplication sets, and streaming checkpointing inside Python |
| **High-Frequency Perception Cost** | Burns the main model on every text search, scroll-end check, and ad popup | Zero-cost local OCR + `~$0.0001/call` lightweight decision model tiered fallback |
| **Error Handling** | Main model guesses what went wrong post-hoc from screenshots | 17ms Pre-Tap Local Drift Guard + piggyback popup/safety sentinels + exact-line fail-fast errors |

![Toco System Architecture Overview](docs/assets/architecture_v53_en.svg)

---

## At a Glance: Real Device Scripts Written by the Model

Toco avoids rigid, bloated task state machines. Instead, it hands the model a **compact set of orthogonal, ergonomic atomic primitives**. Both snippets below are real scripts autonomously orchestrated by the model on a physical Pixel 8a (comments added for reader clarity):

**Scenario A · Files by Google End-to-End in One Script (Dual-Page Lossless Long Screenshot + Zero-Cost Local OCR + Streaming Persistence)**

```python
# 1. Invoke a glass-box macro to launch the app (pure-vision app-drawer scroll & icon search, zero ADB)
macros.open_app("Files")

# 2. Check for permission dialogs via the lightweight decision model; tap unknown buttons by natural-language intent
if see(condition="A location or notification permission dialog is shown on screen"):
    tap(intent="A permission request dialog is visible; decline authorization by tapping Don't allow or Deny")

# 3. Lossless long-screenshot context: auto-captures frames during slow scrolls and stitches on exit
snapshot("home_top")
with longshot("home_scroll") as home_shot:
    for _ in range(4):
        if not swipe("up", speed="slow_stitch"):  # Returns False when scroll bottom is reached
            break

# 4. Run zero-cost local OCR across the stitched capture and persist immediately—zero intermediate frames sent to the main model
emit({"stage": "home", "ocr": ocr_text(home_shot)})
```

**Scenario B · Google Calculator 52-Step Sequential Verification (Model Maps the Keypad Once, Then Invents a Coordinate Dict & Sequence Helper—`1.39s/step` Pure Execution)**

```python
# 1. After viewing the calculator UI once, the model constructs a full [0..1000] normalized keypad coordinate map
KEYS = {"√": [130, 453], "sin": [377, 519], "AC": [130, 651], "=": [870, 915], ...}

# 2. Custom burst-tap helper: all 52 sequential keystrokes fire directly locally with zero extra vision calls
def press_seq(seq):
    for k in seq:
        tap(xy=KEYS[k], wait="instant")

press_seq(["(", "1", "2", "8", "+", "3", "7", "2", ")", "×", "4", "5", "÷", "1", "5", "="])
s_q1 = snapshot("q1_result")

# 3. Ask the lightweight decision model to verify DEG/RAD mode and extract the displayed answer via local OCR
is_deg = decision_ask("Does the top-left corner of the calculator currently show DEG angle mode?", frame=s_q1)
result = {"q1_ocr": ocr_text(s_q1), "is_deg": is_deg}
```

---

## Technical Blog & Documentation Map

We have documented our setup guide, system architecture, quantitative experiments, External USB Touchscreen engineering, and real-device pitfalls across **12 standalone technical notes** (see [docs/en/README.md](docs/en/README.md)):

| Section | Document | Highlights |
| :--- | :--- | :--- |
| **Setup** | [Full Deployment & AI-Assisted Setup Guide](docs/en/setup-guide.md) | Verified stack (Antigravity + Pixel + Gboard), dual ADB / External USB Touchscreen modes, free AI Studio key & privacy notes, AI setup checklist |
| **Architecture & Philosophy** | [01 · Architecture Overview (3-Minute Read)](docs/en/01-architecture-overview.md) | Paradigm shift, Mermaid architecture diagram, empirical image-reduction comparison |
| | [02 · System Architecture & Atomic Primitives Deep Dive](docs/en/02-architecture-and-primitives.md) | Isolated sandbox, 4 atomic primitive groups, `extract_items`/`distill`/`longshot`, Directory Roadbooks, Glass-Box Macros & Small–Large Model Supervision |
| | [03 · Design Philosophy, Weak-Model Litmus Testing & Emergence](docs/en/03-design-philosophy-and-emergence.md) | Nail zero-blindspot fallback before cutting cost, drop stale assumptions for new models, test API ergonomics with weak models, 3 emergent orchestration cases |
| **Core Experiments** | [01 · Visual Grounding Architecture & Cross-Vendor Benchmarks](docs/en/experiments/01-visual-grounding-evolution.md) | 1,000-item auto-labeling, generative direct-output bake-off (`gpt-6-luna` native pixels `3.7/1000`, `3.5-flash-lite` real apps `92.2%`), 3-generation 0-Token decision grounding (progressive zoom `98.92%` / 7-color dual-image SoM / raw-image `50×50`) |
| | [02 · Lightweight Decision Model Profiling & Tuning Notes](docs/en/experiments/02-decision-model-insights.md) | `A0–A4` ablations, non-CoT 2-image ceiling, `0.0066%` (`0.66‱`) boundary vote-splitting & area-field MRI, no-negation-parentheses rule, 35-item logic ceiling |
| | [03 · Zero-Cost Local Perception Stack (OCR / Stitching / Cards)](docs/en/experiments/03-local-ocr-and-perception-stack.md) | 13-group UVC low-res OCR ablations (debunking CLAHE/CoreML myths), 8-strip vertical long screenshots, Union-Find universal card extraction (`16×` speedup) |
| | [04 · Pre-Tap Drift Guard & Long-Horizon Empirical Validation](docs/en/experiments/04-pre-tap-roi-and-long-horizon.md) | 17ms Pre-Tap Local Drift Guard (11/11 intercepted, 0/1,000 false positives), multi-round real-device evolution (`-58%` runtime), 626-step `94.3%` image-reduction run |
| **Zero-ADB Hardware** | [01 · External USB Touchscreen & Touch-Only CJK Input](docs/en/zero-adb-hardware/01-external-touchscreen-and-input.md) | Standard USB HID touchscreen, UVC 15ms capture, `HID 0x83` screen wake, 66-trial clipboard refresh benchmark (`117ms` vs `876ms`) |
| | [02 · ESP32-S3 Dual-Target Firmware & Bring-Up Guide](docs/en/zero-adb-hardware/02-esp32-s3-firmware-guide.md) | Klipper host–MCU design, dual-core isolation, single-firmware dual profiles, sleep/wake & real hardware pitfalls (open-source `VID 0x1209`) |
| **Field Notes** | [Real-Device System-Level Pitfalls](docs/en/field-notes/real-device-pitfalls.md) | Curated 12+ recurring physical and OS-level GUI traps (ordinary code bugs excluded) |
| **Benchmarks** | [AndroidWorld](docs/en/benchmarks/androidworld.md) · [MobileWorld](benchmarks/mobileworld/README.md) | Environment constraints, pure-vision adapter setup & reproduction commands |

---

## Quick Start (Let Your AI Assistant Set It Up)

> **Currently Verified Environment**: Host client **Antigravity** · Host OS **macOS (Apple Silicon)** · Physical device **Google Pixel (Pixel 8a)** · Soft keyboard **Gboard** *(other MCP clients, device models, and IMEs are pending adaptation)*.

Because real-device setup involves phone-side configuration, optional ESP32-S3 firmware flashing, clipboard bridging, and MCP plugin registration, **the fastest way to get started is to open this repository in Antigravity and copy-paste the prompt below to your Antigravity agent**, which will follow the setup guide step-by-step to run environment checks, configuration, and end-to-end health verification:

```text
Please read docs/en/setup-guide.md in this repository and strictly follow the "Automated Setup Checklist for Your AI Assistant (Antigravity)" at the end to walk me step-by-step through full Toco environment setup, real-device bring-up, and end-to-end health verification. Before starting, ask me whether I want to use "Mode A: Pure ADB Mode" or "Mode B: Zero-ADB External Touchscreen Mode (ESP32-S3 + UVC)".
```

For manual step-by-step installation—or to review prerequisites, free API key privacy notices, and hardware wiring details upfront—go directly to the **[Full Deployment & AI-Assisted Setup Guide →](docs/en/setup-guide.md)**.

---

## Author & Connect

If you are interested in Mobile Agents, GUI Automation, LLM sandbox orchestration, or hardware–software co-design, feel free to reach out:

- **Email**: [hi@xmanguo.men](mailto:hi@xmanguo.men)
- **GitHub Issues / Discussions**: Ideas, critiques, and real-device war stories are always welcome.

## License

Released under the **[Apache License 2.0](LICENSE)**.

---

<sub>**Disclaimer**: This project is intended strictly for academic research, GUI agent benchmarking, and testing on devices for which you hold explicit authorization. The hardware-in-the-loop (HID) backend is designed to provide an OS-decoupled, non-invasive unified control interface across platforms (such as Android and iOS), not to circumvent application risk controls or security boundaries. Any use of this project that violates third-party terms of service, bypasses security restrictions, or performs unauthorized automation is strictly prohibited; users assume sole responsibility for all outcomes arising from its use.</sub>
