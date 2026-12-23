# 01 · Architecture Overview: Toco in 3 Minutes

> **Language**: **English** | [简体中文](../zh-CN/01-architecture-overview.md)

## Problem Statement in One Sentence

Almost every pure-vision mobile agent runs the same tight loop: **capture a high-res screenshot → send it to an expensive multimodal LLM → emit a single tap → wait for the phone to settle → capture another screenshot and send it back to the LLM**.

That loop looks sleek in a 5-step demo, but the moment you enter real-world 30–600 step long-horizon workflows, it hits three walls at once:
1. **Slow and expensive**: Every scroll, back press, and popup dismissal pays for a full multimodal reasoning turn on the frontier model.
2. **Context explosion and long-horizon amnesia**: Dozens or hundreds of historical screenshots rapidly saturate the context window; by screen 6, the model forgets which items it already inspected on screen 2 and starts re-tapping in circles.
3. **Brittle device access**: Many stacks lean heavily on ADB accessibility trees (XML), breaking down on custom-drawn UIs, Flutter/game canvases, or real devices where developer debugging cannot be enabled.

Toco's solution is direct: **split mobile interaction into "brain-level orchestration" and "local / lightweight execution"—let the LLM write readable Python scripts, offload high-frequency, mechanical, local vision work to zero-cost local OCR and a `~$0.0001/call` 0-Token Lightweight Decision Model, and connect to the physical phone strictly through pure vision and pure touch.**

---

## Architecture at a Glance

```mermaid
flowchart TB
  subgraph L1["01 · Planning & Small–Large Model Supervision"]
    direction LR
    Commander["L3 Main Commander · Reads Roadbooks & Scripts Directly · Keyframes Only"]
    Subagent["L2 Lightweight Subagent (Optional) · operator / read-only explorer · 6/9-Panel Inspection"]
    Commander <-->|"On-Demand Delegation / Grid Inspection"| Subagent
  end

  subgraph Knowledge["Directory Roadbooks & Glass-Box Macros"]
    direction TB
    Roadbook["index.md (User Tips Pinned Top) + pages/*.md + macros.py (Glass-Box Source)"]
  end

  subgraph L2["02 · Sandboxed Python Orchestrator & Real-Time Guardrails"]
    direction TB
    Sandbox["run_script Isolated Sandbox · 0ms AST Gate · 4 Orthogonal Primitive Groups · emit() Checkpointing"]
    Guard["Real-Time Guardrail Gate · Piggyback Popup/Safety Sentinels · 17ms Pre-Tap Local Drift Guard · Fail-Fast Exact Line Stop"]
    Sandbox --> Guard
  end

  subgraph L3["03 · Tiered Pure-Vision Perception & Lightweight Decision Engine"]
    direction LR
    Local["Zero-Cost Local Engine · Pluggable OCR / exact_text Direct Tap / 8-Strip Lossless longshot"]
    Decision["Lightweight Decision Engine (~$0.0001/call) · Raw-Image & Progressive Zoom / extract_items / decision_filter"]
    Local -.->|"Cache Miss / Semantic Needed"| Decision
  end

  subgraph L4["04 · Pure-Vision, Touch-Only Device Abstraction Layer (Zero XML)"]
    direction LR
    Device["ESP32-S3 200Hz External USB Touchscreen + UVC 15ms Capture + Clipboard-Chip Touch Input (Isomorphic ADB Support)"]
  end

  subgraph Audit["Black-Box Trace & Audit"]
    direction TB
    Trace["SQLite Trace Store · Step Latency & Evidence Frames · Out-of-Process 100x Briefing Compressor"]
  end

  Commander <-->|"Query / Distill Experience"| Roadbook
  Roadbook -->|"Silently Mounts macros.*"| Sandbox
  L1 -->|"Dispatches Complete Python Script"| Sandbox
  Guard -->|"Local-Free First / Semantic Routing"| L3
  Guard -->|"Drift Check Passed → Physical Touch"| Device
  Device -->|"UVC 15ms Live Frame Stream"| L3
  L3 -.->|"Structured Results + Keyframes"| L1
  L2 -.->|"Full-Chain Audit Logging"| Trace
```

The execution pipeline consists of **4 primary layers plus 2 cross-cutting pillars**, each with crisp ownership:

1. **01 · Planning & Small–Large Model Supervision (Keyframes Only, Zero Frame-by-Frame Micromanagement)**
   - **L3 Main Commander** queries the target app's **Directory Roadbook** on demand (including pinned user tips, page maps, and Glass-Box Macro source code) and **writes a complete Python control script without seeing a single screenshot**. It only inspects images when encountering an unmapped page, auditing final evidence frames, or handling a safety halt.
   - **L2 Lightweight Subagent (optional, e.g., `Flash-Lite`)** handles read-only exploration/roadbook drafting on unfamiliar apps or context-isolated short sub-stages. After viewing a screenshot, it is equally permitted to output direct `[0..1000]` normalized coordinates (with automatic `crop_zoom` mapping), backed by a 10-step budget pause, a 0-Token loop watchdog, 6/9-panel incremental inspection collages, and an out-of-process 100× briefing compressor—balancing low cost with high reliability.
2. **02 · Sandboxed Python Orchestrator & Real-Time Guardrails (Free-Form Scripting + Gated Execution)**
   - Runs scripts inside an isolated child process with zero host filesystem or network access (`0ms` AST static gate), pre-injected with 4 minimal orthogonal primitive groups (touch gestures / screen inspection & guards / explicit snapshots & long screenshots / offline OCR, decision primitives, and glass-box macros). Supports arbitrary loops, deduplication sets, custom helper functions, and `emit()` streaming checkpoints.
   - Every outgoing action passes through three **real-time guardrails**: zero-friction piggyback popup/safety sentinels, the **17ms Pre-Tap Local Drift Guard** (blocking mis-taps when a button shifts right after coordinates are computed), and fail-fast stops pointing to the exact failing Python line number.
3. **03 · Tiered Pure-Vision Perception & Lightweight Decision Engine (Free First, Paid Only When Needed)**
   - **Zero-Cost Local Perception Engine**: Exact-text tapping, full-frame OCR, and 8-strip lossless vertical long-screenshot stitching all run locally for `$0` (pluggable Apple Vision / RapidOCR backend with 60s lazy memory reclamation).
   - **0-Token Lightweight Decision Engine (`Decision`)**: Whenever local OCR misses—or when handling icon-only controls, universal card extraction (`extract_items`), list filtering, or text distillation—requests route seamlessly to the lightweight vision decision model (avg latency `~0.9s`, `~$0.0001/call`), piggybacking ad-popup, broken-load, and safety-redline checks on the same image encoding for virtually free.
4. **04 · Pure-Vision, Touch-Only Device Abstraction Layer (Zero XML, Supports Zero-ADB Physical Peripherals)**
   - Standardizes on `[0..1000]` normalized coordinates and never touches accessibility trees. The underlying `DeviceDriver` transparently supports both the **Zero-ADB External USB Touchscreen** (ESP32-S3 200Hz standard USB HID multi-touchscreen + UVC 15ms capture card + clipboard-chip touch-only input) and standard ADB (ADB mode optionally enables a `0ms` `foreground_app()` shortcut; zero-ADB mode operates 100% purely visually).
- **Two Cross-Cutting Pillars**: (1) **Directory Roadbooks & Glass-Box Macros** (enabling zero-screenshot scripting upward while silently mounting `macros.*` downward into the sandbox); (2) **Black-Box Trace & Audit** (SQLite step-level latency/evidence storage + out-of-process 100× briefing compressor).

---

## How Much Vision Overhead Does This Eliminate?

End-to-end benchmarks on a physical Google Pixel 8a make the compression ratio immediately clear:

| Real-Device Benchmark Batch | Physical Device Actions | Images Inspected by Main Model | Image Rate / Reduction | Total Lightweight Decision Spend |
| :--- | :---: | :---: | :---: | :---: |
| **Traditional Frame-by-Frame GUI Agent (Baseline)** | `N` steps | `≥ N` images | `100%` (baseline `1.0×`) | — |
| **Cross-12-App 20-Task Steady-State Run (Round 4)** | 360 steps | 111 images | `30.8%` (**69.2% fewer images**) | `$0.0432` (`$0.0022/task`) |
| **Official / System Apps 10-Task Demo** | 324 steps | 81 images | `25.0%` (**75.0% fewer images**) | `$0.0396` |
| **Major E-Commerce App 34-Product 60.9-Min Deep Research** | 626 steps | 36 images | **`5.7%` (94.3% fewer images · 17.4× compression)** | `$0.2816` |

Even more telling: **every full-screen visual input saved from the main model costs only `$0.00029–$0.00048` on the underlying decision model**, while slashing average per-task wall-clock time from the `6.2 min` baseline down to `2.6 min` (and down to `1.39 s/step` pure execution on sequential tapping workloads).

---

## Where to Go Next

- Want to inspect the exact atomic primitives exposed inside the sandbox, how Directory Roadbooks work, and how Glass-Box Macros plug in? Continue to → **[02 · System Architecture & Atomic Primitives Deep Dive](02-architecture-and-primitives.md)**
- Want the engineering philosophy behind Toco—why we test APIs with weak models, why we killed declarative FSMs for Python, and how models produce emergent scripts? Continue to → **[03 · Design Philosophy, Weak-Model Litmus Testing & Emergence](03-design-philosophy-and-emergence.md)**
