---
slug: google_translate
app_name: Google 翻译
alias: translate
aliases: [translate, Google Translate, 翻译, Translate]
packages: [com.google.android.apps.translate]
updated_at: 2026-12-20
---
# Google 翻译（Google Translate）

## 用户个人经验（最高优先级）
- （暂无）

## App 设计逻辑与认知总览
- 包名：`com.google.android.apps.translate`，桌面/抽屉图标名称通常为「翻译」或「Translate」，可用 `macros.open_app("翻译", package="com.google.android.apps.translate")` 打开。
- **核心结构**：首页底部为「源语言 ⇄ 目标语言」双语言按钮（左源右目），上方大面积区域为「翻译文字」输入入口。
- **避坑提醒（网络与代理）**：未下载离线语言包时依赖联网翻译；若结果页出现红色卡片提示「无法翻译 / 请检查网络连接，然后重试」，需先确认网络/代理连通后再点「重试」。

## 页面导航地图
- `home`：首页与文本输入页（语言方向切换、输入文本与提交翻译）
- `result`：翻译结果页（原文/译文对照、拼音/音译及多目标语言原地切换）
- `language_picker`：语言选择页（顶部搜索语言并点左侧文字选中）
