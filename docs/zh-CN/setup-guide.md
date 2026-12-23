# 完整部署与 AI 辅助安装指南（Setup Guide）

> **Language**: [English](../en/setup-guide.md) | **简体中文**

> **这份文档写给两个读者**：既供开发者手动按步骤完成配置，也可以**直接交给你的 AI 编程助手（Antigravity）**，让它对照文末的「AI 助手分步协装清单」一步步检查环境、烧录固件并验证跑通。

---

## 一、当前支持范围与前置条件

在动手前，请先核对当前已完整实测的支持边界，避免踩到未适配环境的坑：

| 维度 | 当前已验证支持 | 待适配（Roadmap） |
| :--- | :--- | :--- |
| **宿主 AI 客户端** | **Antigravity**（完整配置含主控 Agent、子代理与 Skill） | Claude Code / Codex / 其他标准 MCP 客户端 |
| **宿主机系统** | **macOS（Apple Silicon）**（原生自带免费 Apple Vision OCR） | Linux / Windows（需切换 RapidOCR 等跨平台后端） |
| **手机型号与系统** | **Google Pixel 系列（实测 Pixel 8a / Android 17）** | 其他 Android 品牌机型与 iOS 全链路 |
| **手机软键盘** | **Gboard**（依赖顶部剪贴板建议胶囊实现纯触控中文输入） | 其他第三方中文输入法 |
| **真机接入方式** | ① **纯 ADB 模式**（零硬件快速体验）<br>② **零 ADB 外接触控屏模式**（ESP32-S3 + UVC 采集卡） | — |

---

## 二、手机端通用前置设置（两种接入模式均需完成）

1. **输入法切换为 Gboard 并开启剪贴板建议条**：
   - 将系统默认输入法设为 **Gboard**；
   - 进入 `Gboard 设置 → 剪贴板`，开启 **「在建议条中显示最近复制的文字和图片」**（纯触控一键上屏中文/Emoji/URL 的核心通道）。
2. **导航方式切换为「三按钮导航」**：
   - 进入 `系统设置 → 系统 → 导航模式`，勾选 **三按钮导航**（返回 / 主页 / 多任务）。
   - 原因：Android 外接物理触摸屏场景下，底部三按钮比全面屏边缘手势更稳健，可保证返回/回桌面 100% 一致触发。
3. **屏幕与锁屏设置（推荐）**：
   - 如需无人值守长程运行，建议**临时关闭锁屏密码（设为「无」或「滑动」）**，并将自动息屏时间拉长（或接电源保持唤醒），避免中途息屏锁死；
   - 外接触控屏模式下可通过标准 `HID 0x83` 唤醒亮屏（详见 [零 ADB 硬件专题](zero-adb-hardware/01-external-touchscreen-and-input.md)）。
4. **安装并授权局域网剪贴板桥接 App（用于纯触控中文输入）**：
   - 将手机与 Mac 连入同一局域网 Wi-Fi；
   - 安装随仓提供的轻量剪贴板桥接 APK（仅调用标准 `ClipboardManager.setPrimaryClip`，**无需无障碍权限、不接管系统输入法**）；
   - 打开一次完成前台保活授权，在 `.env.local` 中配置手机局域网 IP、端口（默认 `8765`）与自定义 Bearer Token。

---

## 三、选择你的真机接入模式

### 模式 A：纯 ADB 模式（零硬件成本，5 分钟快速体验）

如果手头暂时没有外接触控屏硬件，可以直接用标准 ADB 体验 Toco 完整的 Python 编排、OCR 与决策模型链路（依然保持 **100% 纯视觉、零 XML 无障碍树**）：
1. 在手机「开发者选项」中开启 **USB 调试**（或同一局域网下的 **无线调试**）；
2. 用 USB 线连接 Mac（或 `adb pair` / `adb connect` 无线连接），终端执行 `adb devices` 确认设备为 `device` 状态；
3. 在 `.env.local` 中配置设备驱动为 ADB 模式即可。

### 模式 B：零 ADB 外接触控屏模式（ESP32-S3 + HDMI UVC 采集卡）

适合追求 **15ms 极速截屏** 与 **日常完全不开启 ADB 调试通道** 的完整硬件形态：
- **硬件清单**：支持 DP Alt Mode 视频输出的手机（Pixel 8a+）+ Type-C 分线扩展坞（PD 供电 + HDMI 输出 + USB-A 口）+ 1080p UVC HDMI 采集卡 + ESP32-S3 双 USB 开发板（CH343 串口 + 原生 USB OTG）。
- **物理接线拓扑**（注意 ESP32-S3 两个 USB-C 口功能不同，切勿反插）：

```mermaid
flowchart LR
    Phone["Android 真机 (Pixel 8a)"] <-->|"Type-C 主线 (视频 + HID + 供电)"| Hub["Type-C 扩展坞 (HDMI + USB-A + PD)"]
    PD["PD 充电头"] -->|"供电"| Hub
    Hub -->|"HDMI 1080p@60Hz"| Cap["UVC HDMI 采集卡"]
    Cap -->|"USB 3.0 视频流 (15ms)"| Mac["宿主机 Mac (Toco 引擎)"]
    Mac <-->|"USB-C #1: UART / COM 口"| ESP["ESP32-S3 双口开发板"]
    ESP -->|"USB-C #2: 原生 USB OTG (纯 HID 触控屏)"| Hub
```

- **首次配置的丝滑技巧（仅初次装机使用无线 ADB）**：
  - 首次烧录与联调阶段，按上图接好数据线并**临时开启一次无线 ADB**，让 AI 助手一次性辅助完成：
    1. 通过 ESP-IDF（`idf.py flash` 或独立命令行工具 `uvx esptool`）编译并烧录 ESP32-S3 200Hz 外接触控屏固件（详细引脚、烧录命令与 4 大硬件踩坑见 [ESP32-S3 固件与 Bring-up 指南](zero-adb-hardware/02-esp32-s3-firmware-guide.md)）；
    2. 通过 ADB 安装局域网剪贴板桥接 APK 并自动验证接口连通；
    3. 自动标定 UVC 采集卡画面黑边裁剪区域与触摸屏坐标映射。
  - 全部联调通过后，**即可关闭无线 ADB 并拔除调试连接**，此后日常运行 100% 走物理外接触控屏 + UVC 实时画面回流！

---

## 四、宿主机依赖、OCR 引擎与决策模型 API Key 配置

### 1. 安装 Python 环境与项目依赖

```bash
# 需要 Python 3.12+，推荐使用 uv
uv sync
cp .env.example .env.local
```

### 2. 本地 OCR 引擎说明（可插拔）

Toco 默认通过 `OcrBackend` 接口解耦本地识别引擎，可在 `.env.local` 中按需切换：
- **`vision`（默认，零额外下载）**：直接调用 macOS 原生 Apple Vision 框架（叠加 `2× Bicubic` 预处理），**0 MB 常驻内存**、单帧约 `220ms`，开箱即用；
- **`rapidocr` / `hybrid`（可选高精度模式）**：针对 UVC 低清采集卡的密集小字与标点场景，首次启用会自动下载约 `20MB` 的 `PP-OCRv5_mobile` 模型权重，并在独立子进程中运行（**空闲 60 秒自动退出归还内存**）。

### 3. 配置 Google 决策模型 API Key（支持免费额度）

Toco 的高频视觉决策引擎默认使用 Google 轻量决策模型（如 `gemini-decision-2`），你可以直接在 **[Google AI Studio](https://aistudio.google.com/)** 申请 API Key 填入 `.env.local`：
- **个人开发者零成本上手**：Google AI Studio 目前提供非常慷慨的**免费层级额度**，个人日常体验、调试和跑常规任务完全够用。

> [!CAUTION]
> **重要隐私与安全提醒（免费 API Key 必读）**
>
> Google AI Studio 免费层级（Free Tier）的 API 请求数据可能会按其服务条款被用于模型评估与改进。
> - **开启免费 Key 时，切勿在手机上操作任何包含银行卡、密码、个人身份证件、私密聊天或公司内部机密的页面！**
> - 如需在含敏感信息的个人/生产环境使用，请务必切换至具备数据不用于训练承诺的 **付费 API 账户（Paid Tier）** 或 **Google Cloud Vertex AI**。

### 4. 一键环境体检与接入 Antigravity

```bash
# 一键检查：手机连接、截屏通道、本地 OCR、剪贴板桥接、决策模型连通性
uv run toco doctor --probe-gemini
```

全部显示绿色通过后，将仓内 `.agents/plugins/toco` 插件（含 MCP Server 启动项、主控/子代理定义与 `toco-android` Skill）配置到 **Antigravity** 中并重启生效即可开始自然语言控机。

*(注：目前完整 Agent / Skill 协同提示词仅针对 **Antigravity** 完成了真机适配与测试；针对 Claude Code、Codex 等其他标准 MCP 客户端的适配模板列在后续计划中。)*

---

## 五、给 AI 助手（Antigravity）的自动化协装清单

如果你正在使用 Antigravity，可以直接把本文件发给它，并说 **「请按照 `docs/setup-guide.md` 的 AI 协装清单一步步帮我完成 Toco 环境搭建与体检」**。AI 助手请严格按以下顺序协作：

1. **确认目标环境与接入模式**：
   - 先询问用户：① 选择 **纯 ADB 快速体验** 还是 **ESP32-S3 + UVC 外接触控屏模式**；② 手机是否为 Pixel 且已安装 Gboard。
2. **宿主机基础环境检查与安装**：
   - 检查 macOS 版本、`python3`（≥3.12）、`uv` 与 `adb` 是否就绪；执行 `uv sync` 安装依赖；若 `.env.local` 不存在则从 `.env.example` 生成并提醒用户填入决策模型 API Key（**务必口头复述 AI Studio 免费 Key 的隐私红线提醒**）。
3. **手机端前置设置核对（指导用户操作）**：
   - 逐项确认：Gboard 已设为默认输入法并开启剪贴板建议条、系统已切为三按钮导航、锁屏密码已按需关闭、手机与 Mac 在同一局域网。
4. **分模式联调**：
   - **纯 ADB 模式**：引导连接 USB 或无线 ADB → 执行 `adb devices` 验证 → 安装并授权剪贴板桥接 APK；
   - **外接触控屏模式**：引导先连线并临时开启无线 ADB → 协助完成 ESP32-S3 固件编译与烧录（参考 [ESP32-S3 指南](zero-adb-hardware/02-esp32-s3-firmware-guide.md)）→ 安装验证剪贴板桥接 APK → 校验 UVC 视频设备号与黑边裁剪 → 全部通过后提醒用户可关闭无线 ADB。
5. **可选 OCR 引擎准备**：
   - 默认确认 Apple Vision `2× Bicubic` 正常可用；若用户选择 `rapidocr` / `hybrid`，触发一次冒烟测试自动拉取 `PP-OCRv5_mobile` 权重并核对首帧输出。
6. **端到端验收**：
   - 运行 `uv run toco doctor --probe-gemini`，逐项确认所有检测项绿灯通过；
   - 指导用户在 Antigravity 中确认 `toco` 插件与 MCP Server 已启用，最后做一次只读 `observe()` 验证端到端画面回流成功！
