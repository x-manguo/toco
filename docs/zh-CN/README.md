# Toco 技术文档与实验博客总目录

> **Language**: [English](../en/README.md) | **简体中文**

本目录沉淀了 Toco 在 Pixel 8a 真机上搭建并跑通长程任务期间的部署指南、架构设计、定量实验、硬件攻关与真实踩坑。所有实验均如实标注样本量与边界条件。

---

## 推荐阅读路线

- **快速上手安装（含 AI 助手协装）**：
  1. [完整部署与 AI 辅助安装指南](setup-guide.md)
- **只有 3 分钟（快速看懂核心创新）**：
  1. [01 · 架构速览](01-architecture-overview.md)
  2. [03 · 设计哲学、弱模型试金石与涌现实录](03-design-philosophy-and-emergence.md)
- **关注 Agent Harness / 工具与大模型协同**：
  1. [02 · 系统架构与原子工具箱深潜](02-architecture-and-primitives.md)
  2. [决策模型摸底与调教手记](experiments/02-decision-model-insights.md)
  3. [低成本本地感知闭环（OCR / 长截屏 / 通用大卡片抽取）](experiments/03-local-ocr-and-perception-stack.md)
- **关注纯视觉定位与真机稳定性**：
  1. [视觉定位架构与跨厂商横评（生成式直出 & 0-Token 决策三代方案）](experiments/01-visual-grounding-evolution.md)
  2. [点击前 17ms 防漂移与 626 步长程实证](experiments/04-pre-tap-roi-and-long-horizon.md)
  3. [真机实战系统级避坑录](field-notes/real-device-pitfalls.md)
- **关注零 ADB 纯物理触控屏硬件接入**：
  1. [零 ADB 外接触控屏全栈方案与中文输入法突围](zero-adb-hardware/01-external-touchscreen-and-input.md)
  2. [ESP32-S3 双端外设固件与 Bring-up 指南](zero-adb-hardware/02-esp32-s3-firmware-guide.md)

---

## 全量专题索引（共 12 篇）

### 一、部署与快速上手
1. [setup-guide.md](setup-guide.md) — **完整部署与 AI 辅助安装指南**：支持范围（Antigravity + Pixel + Gboard）、手机端前置设置、纯 ADB / 外接触控屏双模式接入、本地 OCR、Google AI Studio 免费 Key 与隐私红线提醒，以及给 AI 助手的自动化协装清单。

### 二、架构与设计哲学
2. [01-architecture-overview.md](01-architecture-overview.md) — **3 分钟看懂 Toco**：从「逐帧点屏」到「自由脚本编排 + 决策协同」，Mermaid 全景架构与真机实测省图对比。
3. [02-architecture-and-primitives.md](02-architecture-and-primitives.md) — **架构与原子工具箱深潜**：隔离 Python 沙盒、4 组正交原语、`extract_items` / `distill` / `longshot` 小巧思、免费搭便车守卫、目录化路书（含个人经验、不看图直接编排）、透明玻璃盒宏与大小模型协同监督。
4. [03-design-philosophy-and-emergence.md](03-design-philosophy-and-emergence.md) — **设计哲学与超预期涌现**：先死磕零死角兜底再降本、顺应新模型实测解封、用老旧弱模型测 API 顺手度的方法论、放弃 Worker/FSM 转向 Python，以及 3 个真实涌现编排案例。

### 三、核心实验专题（`experiments/`）
5. [experiments/01-visual-grounding-evolution.md](experiments/01-visual-grounding-evolution.md) — **视觉定位架构与跨厂商横评**：千题自动采标、生成式直出横评（`gpt-6-luna` `detail="original"` 原生像素 `3.7/1000`、`gemini-3.5-flash-lite` 真实 App `92.2%` 与 XML 标注抽检备注）、本地 500M–4B 小模型离线摸底，以及面向 0-Token 决策模型的三代架构（逐级缩放盲测 `98.92%` / 21 色研究与槽位对齐 7 色双图 SoM `28/28 = 100%` / 裸图 `50×50` `100%`）。
6. [experiments/02-decision-model-insights.md](experiments/02-decision-model-insights.md) — **决策模型摸底与调教手记**：`A0–A4` 描述消融、非 CoT「2 图黄金上限」、万分之 `0.66` 压线拆票与面积场 MRI、中心圆死锁、`"uncertain"` 三分类 `0/250` 塌缩、1D 幽灵交叉格、OpenAI `/v1/decisions` 0-based 槽位碰撞（`8.3% → 100%`）、禁否定括号铁律、三段式意图、35 题逻辑上限与免费搭便车哨兵。
7. [experiments/03-local-ocr-and-perception-stack.md](experiments/03-local-ocr-and-perception-stack.md) — **完整低成本本地感知闭环**：UVC 低清 `486×1080` 下的本地 OCR 13 组消融（破除 CLAHE/拉普拉斯/CoreML 迷思）、`1.15GB` 内存 60s 惰性回收、8 竖带无损长截屏、灵感源于信息流提纯的通用并查集大卡片抽取 `extract_items`（提速 16×）。
8. [experiments/04-pre-tap-roi-and-long-horizon.md](experiments/04-pre-tap-roi-and-long-horizon.md) — **真机稳健性与长程压缩实证**：点击前 17ms 局部画面防漂移哨兵（11/11 拦截、0/1,000 误伤）、四轮 80 任务真机演进（耗时 -58%、费用 -74%、L2 揭封 6.2×）、626 步省图 94.3% 压测与速度账本。

### 四、零 ADB 外接触控屏专题（`zero-adb-hardware/`）
9. [zero-adb-hardware/01-external-touchscreen-and-input.md](zero-adb-hardware/01-external-touchscreen-and-input.md) — **零 ADB 外接触控屏与中文输入突围**：标准 USB HID 触摸屏 + UVC 15ms 采集 + 黑边三坐标映射 + 纯 USB `HID 0x83` 幂等亮屏 + 66 次无时钟误差剪贴板刷新实测（建议胶囊 `117ms` vs 历史面板 `876ms`）与纯触控 API 收口。
10. [zero-adb-hardware/02-esp32-s3-firmware-guide.md](zero-adb-hardware/02-esp32-s3-firmware-guide.md) — **ESP32-S3 双端 USB HID 固件与 Bring-up（v0.3.0）**：Klipper 上下位机、双核隔离、单固件 NVS 双 Profile（Android 触控+控制键 `0x4001` / iOS 三接口键鼠 `0x4002`）、双层休眠唤醒与 11 条真实硬件避坑。

### 五、真机实战避坑录（`field-notes/`）
11. [field-notes/real-device-pitfalls.md](field-notes/real-device-pitfalls.md) — **系统级真机 GUI 自动化避坑录**：精选 12+ 条高频复发的物理与系统级陷阱，以及「主模型写脚本太顺手后，小模型子代理的真实生态位」与进程外百倍压缩简报器。

### 六、榜单评测说明（`benchmarks/`）
12. [benchmarks/androidworld.md](benchmarks/androidworld.md) & [benchmarks/mobileworld.md](benchmarks/mobileworld.md) — **AndroidWorld & MobileWorld 评测框架**（含 MobileWorld 纯视觉源码考证与环境避坑，实测分数待跑完回填）。
