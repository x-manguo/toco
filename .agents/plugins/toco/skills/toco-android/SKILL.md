---
name: toco-android
description: Use when controlling an Android phone via Toco MCP tools (`observe`, `tap`, `swipe`, `type_text`, `locate`, `decide`, `run_python`, `touch_down`, `touch_move`, `move_until`, `touch_up`, `run_plan`, `crop_zoom`, `inspect_run`, `need_human`) or delegating UI tasks to `toco-operator`.
---

# Toco Android 操作技能指南

## 1. 角色分工与 Decision-1 能力边界（编排前必读）

- **主模型（L3 编排者）**：擅长全局观察、规划复杂避障路线、拆解任务、为工具写清晰判断条件、处理异常与高风险决策。
- **Decision-1（快脑视觉裁判，0 思考 Token，~200ms / ~\$0.0002）**：
  - **极度擅长**：单帧具象选择题（偏左/重合/偏右、页面状态分类、弹窗路由）、目标标点复核（`verify_target=True`）、2 阶段找点、循环滚屏终止检查、事后审计（`expect`）、1D 轴二分夹逼校准（0.5°/4px 精度）。
  - **明确弱项（勿硬派）**：**无跨步记忆**，不擅长密集障碍迷宫里的多阶段前瞻几何绕路（容易提前半格拐弯碰障碍）。遇到密集障碍拖拽时，**应由主模型直接给 `waypoints` 或分步 `direction`/`toward` 绕障**，不要指望 `steer` 独闯密集迷宫。

## 2. 三层统一工具体系与组合用法

### 第 1 层：原子操控与感知（随时一步一看亲自微操）
1. **先观察再动作**：任务开始或人工接管恢复后，先 `observe()` 同步画面。
2. **高质量 A3 描述**：`visual_appearance`（文字/图标外观）+ `relative_anchor`（周边参照物）+ 可选 `click_target_hint`。高风险或密集小按钮可加 `verify_target=True`，点击前先打洋红十字准星复核，不准直接取消不误点。
3. **纯触控输入与滑动节奏**：
   - 输入网址或搜索词时（BLE 键盘关闭），保持 `type_text(..., method="gboard_chip", press_enter=False)`，输完后直接点击软键盘右下角的回车/搜索/前往键；
   - 普通列表滚动保持默认 `swipe(..., duration_ms=350)`（刹车式慢滑零过冲）；从桌面拉应用抽屉或顶部下拉通知栏时传 `duration_ms=160`（快滑一拉到位）。
4. **自由步进拖拽 `touch_move`**：所有坐标与距离统一为 `[0..1000]` 归一化空间，支持 4 种自然寻址，每步返回截图：
   - `waypoints=[[x1,y1], ...]`（可尾接 A3）：一口气平滑走完多转弯绕障路径；
   - `direction`（8 方向 `up/up_right/right/...`）+ `distance_norm`（按屏幕短边=1000 等距换算，横竖斜 8 方向物理步长一致）：按方向精确挪动；
   - `toward_norm=[x,y]`（或 A3 + `distance_norm`）：朝目标沿连线前进指定距离而不一步冲过头；
   - 直达定位点或 `(dx_norm, dy_norm)`。
5. **轻量视觉裁决 `decide(question, choices|None, watch_box_norm)`**：按需向 Decision-1 提一次单选或是非题。
6. **只读 Python 计算与图像分析工具箱 `run_python(code, media_id?)`**：遇到复杂算术/金额汇总、日历推算、或精确颜色/RGB 匹配（如调色板取色）时直接用 `run_python`；自动注入无损截图 `img` 与 `[0..1000]` 辅助函数 `sample_rgb` / `sample_hex` / `rgb_distance` / `crop_norm` / `norm_to_px` / `px_to_norm`。

### 第 2 层：本地流式触控闭环 `move_until`（按住不放，实时反馈）
- **1D 精密/跨模态对齐**（`axis="horizontal"|"vertical"`, `advance_direction="auto"`）：手写具象单帧 `under_condition` / `aligned_condition` / `over_condition`（不限滑块/旋转/缩放/液位），自动试探辨向 + 二分收敛。
- **2D 目标贴靠**（`axis="free"`, `release=False`）：平滑滑入目标并用局部高清放大核验 `aligned_condition`，保持按压待主模型确认后 `touch_up`。
- **2D 开放画布微调**（`axis="steer"`）：8 方向 × 3 档步长实时导航（仅适合开放画面平移/微调，不适合密集迷宫长程避障）。

### 第 3 层：声明式路书与审计编排 `run_plan`（熟路批处理 + 异常秒刹）
对熟悉流程或长路书，用 `run_plan(steps=[...])` 一次性下发，减少上下文消耗，最终回传**关键帧拼图 + 现场截图 + `run_id`**：
- `{"op": "do", "action": "...", "args": {...}, "verify_target": true, "expect": "事后审计条件"}`：审计不符立刻刹车；
- `{"op": "repeat_until", "until": "终止条件", "max_iters": 6, "do": {"action": "swipe", "args": {"direction": "up"}}}`：边滚边找；
- `{"op": "branch", "prompt": "...", "cases": {"分支": {"when": "画面特征", "then": [... 或 "bailout"]}}}`：临时视觉路由，遇未知页面直接 `"bailout"` 交回主模型；
- `{"op": "assert", "expect": "检查点条件"}`：纯视觉检查点。

## 3. 异常处理与渐进取证
- 定位 `not_found` 或审计刹车：先看返回的关键帧拼图与现场截图；需要放大看细节用 `crop_zoom`；需排查底层的网格/评分用 `inspect_run(run_id, mode="children"|"detail")` 与 `view_image(media_id)`。
- 出现 `loop_warning` 时立即换策略；密码/验证码/人机校验/支付必须调用 `need_human`。

## 4. 大小模型协同巡检（`subtask_control` + `toco-operator`）
- 派轻量模型跑多步任务降低成本时：L3 先 `subtask_control(action="start", goal=..., checkpoint_every=10)` 再 `invoke_subagent(TypeName="toco-operator", Model="flash_lite", ...)`；
- 每满 `checkpoint_every` 步或触发看门狗（连续无变化/页面 dHash 环路）时，MCP 自动软锁并生成 `StepLedger` + 6 格红点拼图交回 L3；
- L3 仅看拼图 + 最新图（~3k tokens）即可决策：`resume` + `send_message` 原地放行/提醒，或 `takeover` 亲自接管收尾后 `finish`。
