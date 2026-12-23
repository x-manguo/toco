---
slug: google_clock
app_name: 时钟
alias: clock
aliases: [Clock, 时钟]
packages: [com.google.android.deskclock]
updated_at: 2026-12-20
---
# 时钟（Google Clock / `com.google.android.deskclock`）

## 用户个人经验（最高优先级）
- （暂无）

## App 设计逻辑与认知总览
- Pixel 8a 自带时钟 App，桌面应用抽屉显示名称为中文 **`时钟`**（非英文 `Clock`），可用 `macros.open_app("时钟", package="com.google.android.deskclock")` 直接打开。
- 底部常驻 5 个 Tab，从左到右依次为：`闹钟`、`世界时钟`、`计时器`、`秒表`、`就寝时间`。
- 注意：App 会记住上次退出时停留的 Tab（如 `秒表`），打开后应显式点击目标 Tab（如 `tap(exact_text="闹钟")` 或 `tap(exact_text="世界时钟")`）。

## 页面导航地图
- `alarms`：闹钟列表页（查看已有闹钟时间、重复周期与开关状态）
- `alarm_edit`：新增/编辑闹钟页（表盘时间选择与闹钟保存/删除）
- `world_clock`：世界时钟与搜索城市页（查看本机及多城市实时时间）
- `timers`（计时器页）：查看已有或运行中的计时器状态；无计时器时展示默认倒计时输入与快捷预设面板
