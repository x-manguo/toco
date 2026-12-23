<p align="right"><a href="README.md">English</a> · <strong>简体中文</strong></p>

# Toco — 纯视觉、纯触控、决策模型协同编排的手机智能体

> **让大模型写 Python 脚本批量操控真机，用本地 0 元 OCR 与超轻量视觉决策模型接管高频交互，把主模型看图轮次压低 75%～94%。**

[![Pure Vision & Touch](https://img.shields.io/badge/Interface-Pure%20Vision%20%26%20Touch-0D9488?style=flat-square)](docs/zh-CN/zero-adb-hardware/01-external-touchscreen-and-input.md)
[![Zero XML](https://img.shields.io/badge/A11y%20Tree-Zero%20Dependency-2563EB?style=flat-square)](docs/zh-CN/01-architecture-overview.md)
[![Python Sandbox](https://img.shields.io/badge/Orchestration-Python%20Script%20%2B%20Decision-1D4ED8?style=flat-square)](docs/zh-CN/02-architecture-and-primitives.md)
[![Docs](https://img.shields.io/badge/Docs-13%20Technical%20Notes-475569?style=flat-square)](docs/zh-CN/README.md)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache%202.0-0F766E?style=flat-square)](LICENSE)

---

<div align="center">
  <img src="docs/assets/demo_hero_zh.webp" alt="Toco 双栏真机实录动图：左侧 Pixel 8a 纯触控执行科学计算器连击，右侧同步滚动沙盒步骤流（52 步动作仅看 9 张图）" width="920" />
  <br />
  <sub><b>Google 计算器 · 52 步纯触控真机按键 · 主模型仅看 9 张图（省图 83%）· 纯执行 1.39s/步（1× 原速实录，已压缩思考等待）</b></sub>
  <br /><br />
  <h3><a href="https://toco-showcase.pages.dev/?lang=zh">▶ 打开在线三栏交互式实机演示（真机录屏 · 同步步骤 · 完整 Python 脚本）↗</a></h3>
</div>

---

## 排行榜评测结果（Benchmarks）

| 评测基准 | 任务规模 | 感知与接入约束 | 任务成功率 | 效率与看图指标 | 详细评测说明 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **AndroidWorld** | 116 Tasks | 100% 纯视觉 · 零 XML · 纯触控 | `TBD` *(评测中)* | `TBD` | [查看评测说明 →](docs/zh-CN/benchmarks/androidworld.md) |
| **MobileWorld** | Full Suite | 100% 纯视觉 · 零 XML · 纯触控 | `TBD` *(评测中)* | `TBD` | [查看评测说明 →](benchmarks/mobileworld/README.md) |

> 注：以上两项公开榜单分数将在完整跑完后如实回填；点击右侧链接可先查看评测环境约束、纯视觉源码核实记录与指标拆解口径。

---

## 核心亮点

- **100% 纯视觉：无需 ADB，直接作为外接触控屏接入**：不依赖无障碍树（XML），不依赖系统调试通道。既可用标准 ADB 零硬件体验，也可通过自研 **ESP32-S3 标准 USB HID 多点触摸屏（200Hz）+ UVC 15ms 采集卡 + 局域网剪贴板胶囊纯触控中文输入**，直接作为物理外设接入手机。[→ 零 ADB 外设专题](docs/zh-CN/zero-adb-hardware/01-external-touchscreen-and-input.md)
- **决策模型参与 + 自由脚本编排**：主模型不再“点一下、看一张图”，而是直接写 Python 脚本批量控机；本地 0 元 OCR 与超低价轻量决策模型协同负责高频定位、通用卡片提取、列表筛选与顺路弹窗/红线守卫。[→ 架构与工具箱](docs/zh-CN/02-architecture-and-primitives.md)
- **极限视觉压缩与可控速度**：
  - 官方/系统应用 10 任务实测：**324 步真机动作主模型仅看 81 张图（省图 75.0%）**，轻量决策总费仅 `$0.0396`（约 ¥0.28），连续按键任务纯执行低至 `1.39s/步`。
  - 某综合电商 34 款商品 60.9 分钟超长程深研：**626 步真机动作仅看 36 张图（省图 94.3%，视觉输入压缩 17.4×）**，轻量决策总费仅 `$0.28`。[→ 真机实测数据](docs/zh-CN/experiments/04-pre-tap-roi-and-long-horizon.md)
- **透明玻璃盒宏 + 经验路书 + 大小模型协同护栏**：目录化路书置顶沉淀用户个人偏好，让模型**不看图也能直接写脚本**；常用流程宏源码拆盒可见，可直调省 Token 也可按需改写；**内置大小模型协同护栏**（便宜的小模型在短步骤下快而稳但偶有走偏，配合步数预算、死循环监控与 6/9 宫格巡检由主模型把关，既压成本又保完成率）；叠加**点击前 17ms 防画面漂移校验**（11/11 拦截、0/1,000 误伤），遇异常秒级交权不盲操。[→ 设计哲学与涌现](docs/zh-CN/03-design-philosophy-and-emergence.md)

---

## 为什么不逐帧点屏？

| 维度 | 传统逐帧 GUI Agent | Toco（Python 脚本 + 决策模型编排） |
| :--- | :--- | :--- |
| **主模型看图频率** | 每执行 1 步至少传回 1 张全屏截图 | 一次下发多步脚本，仅看关键证据帧（**省图 75%～94%**） |
| **长程任务记忆** | 上下文迅速被几十上百张历史图淹没 | 脚本内自由写循环、变量、去重集合与随时断点落盘 |
| **高频感知成本** | 每次找字、判底、关广告都烧主模型 | 本地 0 元 OCR + `$0.0001/次` 轻量决策模型分级兜底 |
| **异常处理** | 靠大模型事后看图猜哪里点歪 | 点击前 17ms 防画面漂移校验 + 顺路弹窗/红线哨兵 + 报错精确到行号 |

![Toco 系统架构全景](docs/assets/architecture_v53.svg)

---

## 一眼看懂：模型自己写的真实控机脚本

Toco 不写死臃肿的业务状态机，而是把**一组正交、顺手的原子小工具**交到模型手里。下面两段均是模型在 Pixel 8a 真机上自主编排出来的真实脚本片段（注释为面向读者的原理讲解）：

**场景 A · Files by Google 单脚本一镜到底（双页无损长截屏 + 本地 0 元 OCR + 实时落盘）**

```python
# 1. 调用透明宏打开应用（底层纯视觉滑开应用抽屉翻找图标，不依赖 ADB）
macros.open_app("文件极客")

# 2. 用轻量决策模型检查是否弹出权限框；遇到未知按钮直接用自然语言意图定位点击
if see(condition="屏幕上出现了位置权限或通知权限请求弹窗"):
    tap(intent="当前出现权限请求弹窗，需要拒绝授权，点击不允许或拒绝按钮")

# 3. 无损长截屏上下文：循环慢滑自动采帧，离开 with 块时自动拼接成完整长图
snapshot("home_top")
with longshot("home_scroll") as home_shot:
    for _ in range(4):
        if not swipe("up", speed="slow_stitch"):  # 返回 False 表示已滑到底部
            break

# 4. 整张长图直接走本地 0 元 OCR 提取全文并实时落盘，主模型全程无需看中间截图
emit({"stage": "home", "ocr": ocr_text(home_shot)})
```

**场景 B · Google 计算器 52 步连续验算（模型看完一次键盘后自创坐标字典与连击函数，纯执行 `1.39s/步`）**

```python
# 1. 模型先看一眼计算器界面，自己总结出全键盘 [0..1000] 归一化坐标字典
KEYS = {"√": [130, 453], "sin": [377, 519], "AC": [130, 651], "=": [870, 915], ...}

# 2. 自写连击辅助函数，52 次连续按键全部本地直点、零额外视觉请求
def press_seq(seq):
    for k in seq:
        tap(xy=KEYS[k], wait="instant")

press_seq(["(", "1", "2", "8", "+", "3", "7", "2", ")", "×", "4", "5", "÷", "1", "5", "="])
s_q1 = snapshot("q1_result")

# 3. 顺手调用轻量决策模型核对三角函数角度/弧度状态，并走本地 OCR 读取计算结果
is_deg = decision_ask("计算器左上角当前是否显示为 DEG 角度模式？", frame=s_q1)
result = {"q1_ocr": ocr_text(s_q1), "is_deg": is_deg}
```

---

## 技术博客与文档导航

我们将部署指南、架构设计、核心实验、零 ADB 外设攻关与真机踩坑整理为 **12 篇独立专题文档**（详见 [docs/README.md](docs/zh-CN/README.md)）：

| 板块 | 文档 | 核心看点 |
| :--- | :--- | :--- |
| **部署安装** | [完整部署与 AI 辅助安装指南](docs/zh-CN/setup-guide.md) | 支持范围（Antigravity + Pixel + Gboard）、ADB/外设双模式配置、AI Studio 免费 Key 与隐私提醒、AI 协装清单 |
| **架构与哲学** | [01 · 架构速览（3 分钟读懂）](docs/zh-CN/01-architecture-overview.md) | 范式转换、Mermaid 架构图、省图实测对比 |
| | [02 · 系统架构与原子工具箱深潜](docs/zh-CN/02-architecture-and-primitives.md) | 隔离沙盒、4 组原子原语、`extract_items`/`distill`/`longshot`、经验路书、玻璃盒宏与大小模型协同 |
| | [03 · 设计哲学、弱模型试金石与涌现实录](docs/zh-CN/03-design-philosophy-and-emergence.md) | 先零死角兜底再降本、顺应新模型实测解封、用弱模型测 API 歧义、3 个超预期自主编排案例 |
| **核心实验** | [01 · 视觉定位架构与跨厂商横评](docs/zh-CN/experiments/01-visual-grounding-evolution.md) | 千题自动采标、生成式直出横评（`gpt-6-luna` 原生像素 `3.7/1000`、`3.5-flash-lite` 真实 App `92.2%`）、0-Token 决策三代定位（扩展缩放 `98.92%` / 7 色双图 SoM / 裸图 `50×50`） |
| | [02 · 决策模型摸底与调教手记](docs/zh-CN/experiments/02-decision-model-insights.md) | `A0–A4` 消融、非 CoT 2 图上限、万分之 `0.66` 压线拆票与面积场 MRI、禁否定括号、35 题逻辑上限 |
| | [03 · 低成本本地感知闭环（OCR/拼接/抽卡）](docs/zh-CN/experiments/03-local-ocr-and-perception-stack.md) | UVC 低清 OCR 13 组消融（破除 CLAHE/CoreML 迷思）、8 竖带长截屏、并查集通用抽卡提速 16× |
| | [04 · 点击前防漂移与长程压测实证](docs/zh-CN/experiments/04-pre-tap-roi-and-long-horizon.md) | 17ms 局部画面防漂移哨兵（11/11 拦截、0/1,000 误伤）、多轮真机演进耗时 -58%、626 步省图 94.3% |
| **零 ADB 硬件** | [01 · 零 ADB 外接触控屏与中文输入突围](docs/zh-CN/zero-adb-hardware/01-external-touchscreen-and-input.md) | 标准 USB HID 触摸屏、UVC 15ms 采集、`HID 0x83` 亮屏、66 次剪贴板刷新实测（`117ms` vs `876ms`） |
| | [02 · ESP32-S3 双端外设固件与 Bring-up](docs/zh-CN/zero-adb-hardware/02-esp32-s3-firmware-guide.md) | Klipper 上下位机、双核隔离、单固件双 Profile、休眠唤醒与真实硬件避坑（开源 `VID 0x1209`） |
| **实战避坑** | [真机实战系统级避坑录](docs/zh-CN/field-notes/real-device-pitfalls.md) | 剔除普通代码 bug，精选 12+ 条高频复发的真机 GUI 物理与系统级陷阱 |
| **榜单评测** | [AndroidWorld](docs/zh-CN/benchmarks/androidworld.md) · [MobileWorld](benchmarks/mobileworld/README.md) | 评测环境约束、纯视觉薄外壳适配器说明与复现命令 |

---

## Quick Start（让 AI 助手帮你一键装好）

> **当前已验证环境**：宿主客户端 **Antigravity** · 宿主机 **macOS (Apple Silicon)** · 真机 **Google Pixel（Pixel 8a）** · 软键盘 **Gboard**（其他 MCP 客户端、手机机型与输入法暂为待适配）。

由于真机部署涉及手机端前置设置、可选的 ESP32-S3 外设烧录、剪贴板桥接与 MCP 插件注册，**最省心的方式是在 Antigravity 中打开本仓库，直接一键复制下方提示词发给你的 Antigravity 智能体**，让它对照安装指南一步步陪你完成环境检测、配置与端到端体检：

```text
请阅读当前仓库的 docs/zh-CN/setup-guide.md，严格按照文末的「AI 助手自动化协装清单」，一步步帮我完成 Toco 的完整环境搭建、真机联调与体检验收。开始前请先向我确认我打算使用「纯 ADB 快速体验」还是「ESP32-S3 + UVC 外接触控屏模式」。
```

如需手动分步部署，或提前查看前置条件、免费 API Key 隐私说明与硬件接线细节，请直接参阅 **[完整部署与 AI 辅助安装指南 →](docs/zh-CN/setup-guide.md)**。

---

## Author & Connect

如果你对 Mobile Agent、GUI Automation、LLM 沙盒编排或软硬件协同工程感兴趣，欢迎交流探讨：

- **Email**: [hi@xmanguo.men](mailto:hi@xmanguo.men)
- **GitHub Issues / Discussions**: 欢迎提想法、挑刺或交流实机踩坑经验

## License

本项目采用 **[Apache License 2.0](LICENSE)** 开源协议。

---

<sub>**免责声明**：本项目仅用于学术研究、GUI Agent 基准评测及获得合法授权的设备测试。硬件在环（HID）后端旨在提供一套与操作系统解耦、非侵入式的统一控制接口（便于在 Android、iOS 等不同平台间统一架构），而非用于规避应用风控检测。严禁将本项目用于违反第三方服务条款、绕过安全限制或任何未经授权的自动化场景，由此产生的任何后果由使用者自行承担。</sub>
