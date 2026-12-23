---
id: about_phone
title: 关于本机与 Android 版本
parent: home
path: 设置首页 > 关于本机 > Android 版本
summary: 查看设备型号、IMEI、Android 版本、Android 安全更新日期与 Build 号
aliases: [关于手机, 系统版本, 安全补丁, 安全更新, 版本号, Build号]
---
# 关于本机与 Android 版本

## 官方精确名称与避坑
- Pixel 设置首页的一级入口名称为 **`关于本机`**（非「关于手机」），也可直接 `macros.settings.search_setting("Android 版本")` 后调用 `macros.settings.tap_search_result("Android 版本", subtitle="Android 版本")`（搜索结果会出现两张同名卡，指定副标题直达版本详情页）。
- **导航栏遮挡坑点**：在「关于本机」列表向下滚动时，`Android 版本` 条目位于最底部，可能贴着底部虚拟导航栏导致 `tap` 落点受阻；建议多滑一点将其完整露出到屏幕中部再点击。

## 核心信息位置
- 点击 `exact_text="Android 版本"` 进入子页后，首屏直接展示：
  - `Android 版本`
  - `Android 安全更新`（精确到年月日）
  - `Google Play 系统更新`、`基带版本`、`内核版本`、`Build 号`
- ⚠️ **IP 地址避坑**：若手机开启了 VPN / 代理，在「关于本机」底部看到的 `IP 地址` 为 VPN 虚拟网卡地址（如 `172.19.0.1`），而非当前 Wi-Fi 的局域网 IP；真实局域网 IP 须在 `互联网 > 已连接 Wi-Fi > 网络详情` 中查看。
