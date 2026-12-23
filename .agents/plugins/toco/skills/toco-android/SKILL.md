---
name: toco-android
description: Use when controlling the Pixel 8a via the v5.3 `toco_toco-mobile` MCP server (`run_script`, `query_roadbook`, `add_user_tip`, `save_app_roadbook`, `observe`, `tap`, `swipe`, `type_text`, `run_python`, `touch_down`, `move_until`, `subtask_control`, `need_human`).
---

# Toco v5.3 操控与编排指南（`toco_toco-mobile`）

> **硬性约束**：所有手机工具必须调用 MCP 服务器 `toco_toco-mobile`。全链路统一 `[0..1000] × [0..1000]` 归一化坐标，严禁换算物理像素。

## 1. 工具能力全景（24 工具心智模型）

- **单步触控与只读分析**：`observe` / `tap(ocr_text?, visual_appearance?, count=1|2|N)` / `long_press` / `swipe` / `type_text` / `press_key` / `wait` / `crop_zoom` / `record_video`（`tap`/`long_press`/`touch_down` 传 `ocr_text` 走 0 元本地 OCR，同时提供 `visual_appearance` 时漏检/重名自动视觉回退；算图、算术或取色用只读 `run_python`）。
- **流式触控三步链**（按住不放 + 边看边移，如滑块校准、环形菜单、自由拖拽）：`touch_down` `[1/3]` → `touch_move` / `move_until` `[2/3]` → `touch_up` `[3/3]`（不进 `run_script`）。
- **多步剧本编排**：`run_script(code=..., summary=..., profile="full", app=...)`（必填参数名为 `code`），适合确定性连招、批量采集与带视觉/OCR 逻辑的多步流程。
- **下属子智能体协同**（先调 `subtask_control("start", ...)` 开启监管再委派）：
  - `toco-operator`（`Model="flash_lite"`）：轻量执行与定向探路专员，执行过程自动记录步数账本并压缩成**增量九宫格拼图**交回；
  - `toco-explorer`：只读全应用勘测专员，适合为高频使用的陌生 App 梳理完整页面地图草稿。
- **人工接管与运维诊断**：遇到密码、验证码、人机校验、生物识别、支付确认或高危删除时调 `need_human(reason, instruction)`（非阻塞，调用后停手等人工接管，再用 `observe()` 同步）；健康检查用 `doctor`，日志取证用 `inspect_run` / `view_image` / `inspect_subagent_brief`。

> **实战小贴士（按现场情况灵活选用）**：
> - **陌生重复任务，可以先探再编**：在无路书的陌生 App 上要做多条同类操作时，可以先走通第 1 条摸清页面结构与返回特征，再把后续重复工作写进 `run_script` 批量跑；
> - **多层陌生探路，可以派 `toco-operator`**：当某段未知路径预计要跨多层页面摸索（比如 5 步以上、非确定性循环）时，可以交给 `toco-operator` 去走，派工时写清楚**目标、操作边界与停止条件**——由小模型扛掉中间看图，你只看回传的九宫格拼图就能掌握界面组织；若预计只需 1～3 步则自己顺手完成更干脆；
> - **省轮次小习惯**：单步点击不必包成 1 行 `run_script`；已知目标 App 直接 `query_roadbook(app=..., goal=...)`；工具返回已含本地图片 `path` 时直接 `read_file(path)` 即可，无需再绕一轮 `view_image`。

## 2. 决策模型（Decision）的能力边界与三段式 `intent` 写法

`run_script` 里的 `intent`、`see`、`wait_until`、`extract_items`、`decision_*` 和全局守卫，底层都由同一个轻量级图文**决策模型（Decision）**驱动：

1. **它是单次无记忆的图文短推理模型**：每次只看当下这一帧截图（或你传入的纯文本列表）独立作答，不知道上一页发生过什么。描述必须自包含，不要指代「刚才那个」「上面那页」。
2. **它非常擅长**：
   - 理解图文语义并定位抽象控件（未进页面、不知道确切按钮文案时也能精准找对位置并拒识无关项）；
   - 跨区域多条件组合判断（`A 且非 B`、前置状态核验、广告/真实福利弹窗区分、否定与反讽理解）；
   - 容忍局部 OCR 错别字、结合截图与列表归类卡片、单步下一步动作选择。
3. **它的硬边界（交给 Python 算，别硬考它）**：
   - 多步浮点计算、精确单价或比例换算（如 `总值 / (数量 × 规格)`）与临界值比较；
   - 超过约 10 条的精确计数；
   - 深层多步返回栈或历史路径追踪（应由脚本变量或 `macros.back_until` 兜底）。
4. **控件定位路由、三段式 `intent` 与边缘露出契约**：
   - 已知页面上**唯一且确切**的可见文字 → 写 `exact_text="提交"`（走 0 元本地 OCR，已兼容剥离 1～2 位图标伪前缀）；
   - 不确定按钮确切文字、纯图标或有重名/折行风险 → 写 `intent`，按**三段式模板**最稳，且**单条 `intent` 只描述单一明确目标**（勿在一条 `intent` 里并列“点击 A、B 或 C”）：
     > **`[前置动作/当前所处状态] + [本步要达成的业务目的] + [抽象控件角色]`**
     > 示例：`前置步骤已在搜索框输完关键词，现在需要把搜索提交出去，点击确认执行本次搜索的提交按钮`
   - 同时传 `exact_text` + `intent` 时，优先 0 元 OCR 匹配，漏检或重名时自动无缝回退给决策模型。
   - **边缘露出提示**：`tap` 底层会拒点被屏幕上下边缘/导航栏半遮挡的控件；当你用 `while not see(...): swipe(...)` 翻页找「下一步要点击」的目标时，请自己在 `see(...)` 条件中写明「完整露出且未被底部导航栏遮挡」。

## 3. 纯触控原则（无外接键盘假设）

- **连击 / 双击统一用 `tap(..., count=N, interval_ms=80)`**：`count=1` 单击、`count=2` 双击、`count=N` 连点 N 次（如连点软键盘退格键精确删 N 字，或连点 `+`/`-` 调数值）。
- **`type_text(text)` 只做纯触控粘贴上屏**：局域网写入手机剪贴板 → 等待软键盘顶部建议条刷新 → 决策模型精准点击建议胶囊上屏（支持中文/emoji/多行/URL）。**不会隐式清空旧文本，也不会隐式按回车**。若输入框已聚焦且软键盘已弹出，请直接 `type_text(text)` **勿传定位参数**；确需先点输入框时，`intent` 只描述输入框控件，勿含「粘贴/剪贴板」字样以免误点页面自带粘贴按钮。
  - 清空旧内容：显式点击输入框内 `×` 清除按钮，或 `long_press` 软键盘退格键连续删光；
  - 回删若干字：用 `tap(..., count=N)` 连点软键盘退格键；
  - 提交/搜索：显式点击页面搜索按钮，或点击软键盘右下角的搜索/确认键。
- **`press_key` 仅限手机系统导航/物理键**：`back` / `home` / `recent` / `volume_up` / `volume_down`（切勿传 `enter` 或 `delete`，后端直接拒收）。

## 4. `run_script` 能力全景与查阅入口

`run_script` 在隔离 Python 沙盒内运行多步剧本（默认常驻免费搭便车全局守卫：广告弹窗自动关闭并重试、异常页重试 1 次、真实福利与安全红线自动刹车交权；设备宏与所有已建档 App 路书宏均自动全局挂载到 `macros.*` 无需 `import`），提供 4 组预注入原语：

1. **摸手机**：纯触控点击/双击/连击/长按、滑动（返回 `.changed`）、拖拽、双指缩放、纯触控粘贴上屏、系统导航键、档位等待；
2. **看屏幕与守卫**：`see` / `assert_see` / `wait_until` / 0ms `foreground_app` / 主动刹车 `escalate` / 临时覆写守卫 `with guard(...):` / 局部容错 `ActionError`；
3. **留画面**：显式抓帧 `snapshot(tag)`、自动采帧无损竖拼 `with longshot(name) as shot:`（结果统一自动注册进 `data.snapshots`）；
4. **离线算力与决策原语**：0 元本地 `ocr_text`、列表卡片抽取 `extract_items` + `ItemDeduper`、纯文本 1-Shot 批量筛选 `decision_filter`、并行多帧筛图与九宫格拼图 `decision_pick_images`、图文/纯文本是非问答 `decision_ask` 与单选 `decision_choose`、多态原文提纯 `distill`、实时落盘 `emit` 与透明宏 `macros.*`。

> **精确签名唯一查阅入口**：编写 `run_script` 剧本前，请 `read_file` 查阅 MCP 工具文档 `run_script.json`，获取全量原语的精确参数签名、返回对象属性、可用标准库与沙盒约束（此处不再重复抄写 API 字典）。
> **关键常识提醒**：Android 默认热恢复上次页面，勿假设 `open_app` 后一定落在首页；`macros.open_app`、`tap(wait="load")`、`swipe` 均已内置等待，无需外层再叠 `wait("launch")` 或多余 `wait(0.4)`；`with longshot(...)` 内建议统一用 `speed="slow_stitch"`；仅在脚本内需要「抽取卡片 → 筛选 → 点击条目」闭环时调用 `extract_items`，单纯翻屏浏览可直接使用 `snapshot`/`ocr_text`；按住不放的精密微调请走流式触控三步链，不进 `run_script`。

## 5. 目录化路书、混合搜索与经验沉淀（v5.3）

- **统一查/搜入口 `query_roadbook`**：
  - 查某 App 认知总览 + 用户个人经验 + 可用宏：`query_roadbook(app="<App名>")`
  - App 内按意图混合语义搜索（BM25 + 决策模型重排）：`query_roadbook(app="<App名>", goal="<任务意图>")`
  - 0 外部 API 点名直读指定页面与宏源码：`query_roadbook(app="<App名>", pages=[...], macros=[...])`
  - 跨全部 App 全局搜索：`query_roadbook(goal="<意图或经验关键词>")`（`app` 留空）；查设备全局宏源码：`query_roadbook(app="_device", include_macros=True)`。
- **仅 L3 写入（后端对 L2 托管期硬拦截）**：
  - `add_user_tip(app, tip)`：**仅沉淀用户个人偏好/习惯**（最高优先级，绝不覆盖页面地图）；
  - `save_app_roadbook(slug, ...)`：增量沉淀/更新 App 客观页面结构、命名变化与 AST 校验宏（推荐传结构化 `pages` dict，勿写个人私有配置名、账号余额/会员等级或未点击菜单臆测）；
  - 若处于子任务托管期间（尚未 `takeover`/`finish`），L3 调用上述写入工具或 `inspect_subagent_brief` 时需附带 `supervisor_token`。
