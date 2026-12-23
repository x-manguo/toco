# Benchmark 评测说明 · MobileWorld（占位框架）

> **Language**: [English](../../en/benchmarks/mobileworld.md) | **简体中文**

> **当前状态**：`TBD` — 新版 v5.3 适配器迁移与完整评测进行中，跑完后将在此回填真实得分、效率指标与失败归因。下方已先整理好我们在接入过程中完成的 **MobileWorld 官方源码级机制考证** 与 **环境避坑记录**。

---

## 1. 评测结果总览（待回填）

| 版本 / 配置 | 感知模式 | 总体成功率 (SR) | GUI-Only 子集 | Agentic / MCP 子集 | 平均步数 / 看图数 | 单题均耗 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Toco v5.3（纯视觉 · 纯触控）** | Screenshot Only | `TBD` | `TBD` | `TBD` | `TBD` | `TBD` |
| *官方内置基线参考* | Screenshot Only | *待汇总对齐* | — | — | — | — |

---

## 2. MobileWorld 感知机制源码级考证（确认 100% 纯视觉无 XML）

在接入 MobileWorld（`Tongyi-MAI/MobileWorld`, arXiv `2512.19432`）前，我们专门核查了其官方仓库源码，以确认基线对比的绝对公平性：

1. **官方智能体全部 100% 纯截图感知，无 ADB 控件树**：
   - `src/mobile_world/runtime/client.py::get_observation()` 默认仅返回 `"screenshot"`，并将 `"accessibility_tree"` 硬编码为 `None`；若调用方请求 `"accessibility_tree"` 或 `"screenshot_and_accessibility_tree"`，源码直接抛出 `ValueError("Accessibility tree is not supported yet")`。
   - 官方内置的全部 9 类 Agent（含 `mai_ui_agent`、`gui_owl_1_5`、`qwen3vl`、`gelab_agent`、`seed_agent`、`ui_venus_agent`、`memgui_agent`、`general_e2e_agent`、`planner_executor`）均配置为 `observation_type="screenshot"`。
   - *易混淆点说明*：`runtime/controller.py` 中虽然存在 `get_xml()` 方法，但仅服务于底层基础设施与后端 Evaluator 判分，并不会喂给智能体。
2. **与 Toco 的约束对照**：MobileWorld 允许通过 MCP 工具与模拟用户对话交互，动作执行侧默认走 ADB 输入；Toco 保持零侵入继承官方 `MCPAgent` 接口，并在 GUI 交互侧坚持纯视觉 + 纯触控原语。

---

## 3. 接入工程避坑记录（已验证解决）

- **模拟用户 OpenAI 兼容字段导致 Gemini 400 拒收**：MobileWorld 评测框架中的模拟用户（User Agent）在发请求时会附带 `frequency_penalty`、`presence_penalty` 与 `seed` 字段，若直接对接 Gemini OpenAI 兼容端点会触发 `HTTP 400`。我们通过零依赖轻量代理 `benchmarks/mobileworld/user_agent_proxy.py` 在转发层透明清洗不兼容参数后彻底打通。
- **正式评测严格零应用知识卡片**：所有正式 MobileWorld 评测均不加载任何预建应用路书（`TOCO_MW_ROADBOOK_DIR` 保持未设置），严格 100% 纯视觉裸跑。完整薄外壳适配器参数与复现命令见 [benchmarks/mobileworld/README.md](../../../benchmarks/mobileworld/README.md)。

---

## 4. 跑完后计划补充的深度分析章节

1. **GUI-Only vs 混合 MCP / 多轮用户澄清任务分项成绩**。
2. **步骤压缩与看图节省对比**：主模型推理轮次 vs 真实手机执行步数 vs 决策模型开销。
3. **典型长程案例与失败归因分析**（含模拟用户交互边界、跨 App 上下文传递与长页面信息提取表现）。
