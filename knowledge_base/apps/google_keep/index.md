---
slug: google_keep
app_name: Google Keep
alias: keep
aliases: [Keep记事, Keep]
packages: [com.google.android.keep]
updated_at: 2026-12-20
---
# Google Keep（记事）

## 用户个人经验（最高优先级）
- （暂无）

## App 设计逻辑与全局避坑
- 应用抽屉图标名：**`Keep 记事`**（包名 `com.google.android.keep`，主 Activity `com.google.android.keep.activities.BrowseActivity`），优先用 `macros.open_app("Keep 记事", package="com.google.android.keep")` 打开。
- 核心特征：
  - 右下角圆角方形 `+` FAB 按钮点击后**先弹出创建类型菜单**（图片 / 绘图 / 音频 / 清单 / 文本），需再点「文本」或「清单」才会进入编辑页。
  - 笔记编辑页左上角 `←` 自动保存并返回列表。
  - 删除单条笔记有**二次确认弹窗**，且确认删除返回列表时**卡片移除动画延迟超过 0.5s**，需额外等待或再次 `observe` 确认列表已刷新。

## 页面导航地图
- `home_and_note_editor`：主页列表、新建与删除笔记流程（双列瀑布流笔记列表、`+` 创建菜单、标题/正文编辑与安全删除）
