# Benchmark Evaluation · AndroidWorld (Placeholder)

> **Language**: **English** | [简体中文](../../zh-CN/benchmarks/androidworld.md)

> **Current Status**: `TBD` — The v5.3 architecture (restricted Python sandbox orchestration + Decision Model + 17ms ROI drift sentinel) is currently being adapted for a full 116-task evaluation run. Actual scores, ablation breakdowns, and representative execution traces will be populated here once complete.

---

## 1. Evaluation Overview (Pending)

| Version / Configuration | Total Tasks | Success Rate (SR) | Avg. Physical Steps | Avg. Main-Model Images | Avg. Decision Cost | Avg. Task Latency |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Toco v5.3 (Pure Vision · Zero XML)** | 116 | `TBD` | `TBD` | `TBD` | `TBD` | `TBD` |
| *Mainstream Baselines (Published Papers / Leaderboards)* | 116 | *To be aligned* | — | — | — | — |

---

## 2. Evaluation Setup & Strict Constraints

- **Benchmark Suite**: Full official AndroidWorld **116 tasks** (fixed random seed `--seed 30` for deterministic task parameter reproducibility).
- **Execution Environment**: Parallel evaluation on a headless Pixel 6 API 33 emulator cluster with `results.jsonl` checkpoint-resume and per-task visual replay reports.
- **Perception & Action Constraints**:
  - **100% Pure Vision Input**: Android Accessibility Tree (XML / View Hierarchy) is strictly disabled; the agent receives only raw `1080×2400` screenshots.
  - **Aligned Pure-Touch Text Input**: Uses the emulator's native gRPC `EmulatorController.setClipboard` for zero-APK clipboard writes, paired with pure-touch taps on the soft keyboard suggestion chip—matching our real-device pure-touch paradigm.
  - **Zero Task Leakage**: No hardcoded task-specific scripts; the agent has access only to general-purpose atomic primitives and basic system conventions.

---

## 3. Planned Deep-Dive Analysis Sections

1. **Success Rate Breakdown by Difficulty & App Category** (Easy / Medium / Hard; single-app vs. cross-app coordination).
2. **Visual Compression from Code Orchestration on a Standard Benchmark**: Total physical actions vs. main-model image views, plus `run_script` step-count distributions.
3. **Highlight Success Traces**: Representative autonomous Python scripts written by the model for long-list harvesting, cross-app data transfer, and complex multi-field forms.
4. **Complete Error Taxonomy**: Strictly separating visual grounding errors, orchestration logic errors, and emulator/evaluator boundary issues, backed by real execution logs and mitigation directions.
