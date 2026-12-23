# Benchmark Evaluation · MobileWorld (Placeholder)

> **Language**: **English** | [简体中文](../../zh-CN/benchmarks/mobileworld.md)

> **Current Status**: `TBD` — Migration of the v5.3 adapter and full evaluation are currently in progress. Actual scores, efficiency metrics, and failure attributions will be populated here once complete. Below, we document our **source-level verification of MobileWorld's official observation pipeline** and **integration engineering fixes** completed during onboarding.

---

## 1. Evaluation Overview (Pending)

| Version / Configuration | Observation Mode | Overall SR | GUI-Only Subset | Agentic / MCP Subset | Avg. Steps / Images | Avg. Task Latency |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Toco v5.3 (Pure Vision · Pure Touch)** | Screenshot Only | `TBD` | `TBD` | `TBD` | `TBD` | `TBD` |
| *Official Built-in Baselines* | Screenshot Only | *To be aligned* | — | — | — | — |

---

## 2. Source-Level Audit of MobileWorld Perception (Confirmed 100% Pure Vision, Zero XML)

Before integrating MobileWorld (`Tongyi-MAI/MobileWorld`, arXiv `2512.19432`), we audited its official repository source code to ensure strict apples-to-apples baseline fairness:

1. **All official built-in agents use 100% screenshot-only perception with zero ADB view hierarchy**:
   - `src/mobile_world/runtime/client.py::get_observation()` returns only `"screenshot"` by default and hardcodes `"accessibility_tree"` to `None`; if a caller requests `"accessibility_tree"` or `"screenshot_and_accessibility_tree"`, the code raises `ValueError("Accessibility tree is not supported yet")`.
   - All 9 built-in agents (`mai_ui_agent`, `gui_owl_1_5`, `qwen3vl`, `gelab_agent`, `seed_agent`, `ui_venus_agent`, `memgui_agent`, `general_e2e_agent`, and `planner_executor`) are configured with `observation_type="screenshot"`.
   - *Common point of confusion*: Although `runtime/controller.py` defines a `get_xml()` helper, it is used exclusively by underlying test infrastructure and backend Evaluators for scoring—never passed to any agent.
2. **Alignment with Toco's constraints**: MobileWorld permits interacting with a simulated user and MCP tools alongside ADB-backed GUI actions. Toco subclasses the official `MCPAgent` interface non-invasively while strictly adhering to pure-vision + pure-touch primitives on the GUI side.

---

## 3. Verified Integration Pitfalls & Fixes

- **OpenAI-compatible fields from the simulated User Agent trigger Gemini HTTP 400**: MobileWorld's simulated User Agent attaches `frequency_penalty`, `presence_penalty`, and `seed` to its requests, which Gemini's OpenAI-compatible endpoint rejects with `HTTP 400`. We resolved this cleanly using a zero-dependency forwarding proxy (`benchmarks/mobileworld/user_agent_proxy.py`) that transparently strips unsupported parameters.
- **Zero App Knowledge Cards in Official Runs**: All formal MobileWorld evaluations run strictly zero-shot with no pre-built app roadbooks (`TOCO_MW_ROADBOOK_DIR` unset) and zero ADB/XML tree access. See [benchmarks/mobileworld/README.md](../../../benchmarks/mobileworld/README.md) for the exact adapter flags and reproduction commands.

---

## 4. Planned Deep-Dive Analysis Sections

1. **Per-Subset Breakdown**: GUI-Only vs. hybrid MCP and multi-turn user-clarification tasks.
2. **Step Compression & Visual Token Savings**: Main-model reasoning turns vs. actual on-device steps vs. Decision Model spend.
3. **Long-Horizon Case Studies & Error Taxonomy**: Covering simulated-user interaction boundaries, cross-app context transfer, and long-page information extraction performance.
