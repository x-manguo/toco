---
slug: android_settings
app_name: 设置
alias: settings
aliases: [settings, 系统设置, Android设置]
packages: [com.android.settings]
updated_at: 2026-12-19
---
# Android 系统设置（Pixel / 类原生）操作导航

## 用户个人经验（最高优先级）
- 系统设置层级极深，**只要通过路书搜索查到了目标功能的官方精确名称，优先直接用 `macros.settings.search_setting("官方名称")` 从顶部搜索框一步空降**，不要从设置首页一层层往下盲翻。

## App 设计逻辑与交互心智
- 经典深层树状列表结构：顶部固定「搜索设置」输入框，下方按功能域分组（网络和互联网 / 已连接的设备 / 应用 / 通知 / 电池 / 存储空间 / 提示音和振动 / 显示和触控 / 安全和隐私 / 系统 / 关于本机）。
- 路书搜索的核心价值是**把用户的口语需求翻译成系统官方菜单名称 + 告知该子页具体开关/坑点**。

## 页面导航地图（抽象概览，按需按 `goal` 搜索 `pages/*.md`）
- `home`：设置首页（顶部「搜索设置」栏 + 顶层功能分组列表）
- `bluetooth`：已连接的设备 / 蓝牙管理（配对设备列表、蓝牙总开关、连接偏好设置）
- `battery_usage`：应用电池用量与后台限制（控制某 App 后台耗电/禁止后台偷跑、省电模式）
- `wireless_debugging`：开发者选项 → 无线调试（IP 与端口、配对码、无线 ADB 开关）
- `internet_wifi`：网络和互联网 → 互联网 / Wi-Fi 详情（SSID、频段、网速、IPv4/IPv6）
- `display`：显示和触控（亮度、自动熄屏、深色主题、显示大小和文字）
- `storage`：存储空间（已用/总容量、应用/视频/音频等分类及底部「系统」分组占用）
- `language_region`：系统 → 语言和区域（Android 17 首选系统语言、应用语言与区域偏好设置）
- `about_phone`：关于本机（型号、Android 版本号、安全更新与 Build 号）

## 全局高频坑点
- **严禁在 `macros.settings.search_setting(...)` 外层再套无 `exact_text="搜索设置"` 的 `back_until`**：`search_setting` 内部已自带热恢复复位与退回桌面自愈；外层瞎按 `BACK` 极易把设置首页退回桌面。
- **设置搜索结果页防顶栏回显干扰**：搜索后顶部输入框仍显示搜索词本身，推荐紧接使用 `macros.settings.tap_search_result(title, subtitle=None)` 自动屏蔽顶部搜索框并按副标题消歧（例如搜「电池」避开「电池诊断」、搜「语言」选中副标题「系统」的「语言和区域」）。
- 设置全局搜索不索引第三方已安装 App 名称（查单个第三方 App 权限/存储/后台或已安装应用总数需从设置首页进入「应用」→「查看所有 XX 个应用」），且搜索命中某个子项后常先跳到父级菜单并高亮该项，需再点一次才进入详情。
