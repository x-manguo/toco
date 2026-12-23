---
id: home
title: 设置首页
parent:
path: 设置首页
summary: 顶部搜索设置栏与系统顶层分组列表
aliases: [设置主页, 搜索设置]
---
# 设置首页

## 核心控件
- **顶部搜索框**：`exact_text="搜索设置"` / `intent="设置首页顶部「搜索设置」搜索栏"`，`wait="navigate"`。
- **一级列表**：直接用 `extract_items(snapshot("settings"))` 或按精确分组名 `exact_text="电池"` / `exact_text="应用"` / `exact_text="系统"` 点击。
