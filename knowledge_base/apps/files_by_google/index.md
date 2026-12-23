---
slug: files_by_google
app_name: 文件极客
alias: files
aliases: [Files, 文件管理, 文件极客, Files by Google]
packages: [com.google.android.apps.nbu.files]
updated_at: 2026-12-20
---
# 文件极客（Files by Google）

## 用户个人经验（最高优先级）
- （暂无）

## App 设计逻辑与全局避坑
- 简体中文系统下，Pixel 自带文件管理（Files by Google，包名 `com.google.android.apps.nbu.files`）的应用抽屉图标名为 **「文件极客」**（不是 `Files`），打开应用请使用 `macros.open_app("文件极客", package="com.google.android.apps.nbu.files")`。
- **新版已取消底部 Tab 栏**：清理页唯一入口在首页左上角汉堡菜单「≡」侧边抽屉中的「清理」。
- **悬浮双按钮遮挡坑点**：首页底部居中的蓝色悬浮按钮可能遮挡「内部存储空间」卡片右侧，进入该卡片优先使用 `tap(exact_text="内部存储空间", wait="navigate")`。

## 页面导航地图
- `home`：首页（最近文件、类别空间统计「下载/图片/视频/音频/文档/应用」、所有存储空间「内部存储空间 可用空间」）
- `clean`：清理页（左上角「≡」侧边菜单 →「清理」，顶部展示精确「已使用 XX.XX GB，共 XXX GB」）
- `internal_storage`：内部存储空间根目录列表（Alarms / Android / DCIM / Download 等）
