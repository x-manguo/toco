# Toco 工程架构导览（M0 基线）

完整架构设计演进文档见上层研究仓库：`../docs/10-整体架构设计-v0.3.md`。本文件记录 `toco/` 独立工程库中 **M0 最小闭环** 的实际模块划分、硬性边界与后续扩展口。

## 1. 模块分层与依赖方向

```text
Shell A (Antigravity Plugin + Stdio MCP Server / CLI)
  └── toco.hosts (mcp_server.py, cli.py)
        └── toco.runtime (TocoRuntime: 装配、doctor、预算与死循环指纹守卫)
              ├── toco.tools (actions / readonly / locate / text_input / hooks / recorder)
              ├── toco.models (GeminiDecisionsGateway: 平滑限流 + 6次抖动退避 + 持久 HTTPS)
              ├── toco.storage (SQLite WAL RunRecord 文件夹树 + SHA256 MediaStore + 离线 HTML 报告)
              └── toco.devices (HAL 抽象协议 DeviceDriver + 跨进程 flock DeviceGate)
                    └── toco.devices.adb  <-- 唯一允许调用 `adb` 命令的包
```

## 2. M0 已锁定范围与硬性约束

1. **外壳 A 优先**：提供 Stdio MCP Server (`toco-mcp`)、CLI (`toco`) 以及项目级 Antigravity 原生插件包 (`.agents/plugins/toco/`)；外壳 B（独立 Python API 循环 / AndroidWorld 刷榜器）归入 M2。
2. **定位引擎**：生产移植 `d1_expand_v2_guarded`（Stage 1 `5×11` 正交软质心 -> Stage 2 `350×350` 同行宽幅红框 + 四态自适应 `7×7` 正交软质心 -> `vis1 >= 0.65` 自洽矛盾回退 2D `zoom_3stage`），支持 `A3Spec` 结构化视觉描述与 `coord(0..1000)` 直通。
   - **OCR 快车道** (`kind="ocr"`) 与 **本地离线定位模型** (`kind="local_model"`)：**仅预留可插拔接口与占位桩，M0 不接入**。
3. **无点击前帧差拦截 & 绝不静默关弹窗**：
   - `PreTapCheck` 仅保留协议接口，M0 默认 `NoopPreTapCheck`（避免直播/视频/动效页面误杀）；
   - 工具层**绝不**静默关闭弹窗，所有弹窗均随最新截图交由上层模型自治决策。
4. **文本输入显式开关**：
   - `type_text` 向模型显式暴露 `method="clipboard" | "typing"`；
   - M0 实现 `clipboard`（局域网 HTTP 剪贴板桥接，强制绕过系统代理 + ACK 校验 + `Ctrl+V` 粘贴）；
   - `typing`（模拟打字 / HID）仅预留 `TextInputStrategy` 占位桩，绝不在后台静默切换。
5. **HAL 强隔离与跨进程安全**：
   - 全仓库除 `src/toco/devices/adb/` 外严禁出现任何 `adb` 调用（由单测自动扫描守卫）；
   - `AdbDriver` 必须显式绑定设备 serial 与内置物理/逻辑 `displayId`，永不使用无目标 `adb`；
   - `DeviceGate` 基于 POSIX `fcntl.flock` + 进程内 `RLock`，防多进程写冲突且进程崩溃后由内核自动释放锁。
6. **渐进式日志与轻量黑板**：
   - `RunRecord` 单表树状目录存入 SQLite WAL，支持 `inspect_run(run_id, mode="children"|"detail", only_abnormal=...)` + `view_image(media_id)` + `build_collage(...)` + 离线可折叠 HTML 报告导出；
   - `note` 提供轻量可选 `TaskState` 便签，不强制逐步打勾。

## 3. 预留扩展位（M1 / M2 / M3）

- **M1**：流式连续触控（`DeviceDriver.touch_down / touch_move / touch_up` 已预留接口）、`move_until(release=True|False)`、循环帧缓冲与更多 App 路书。
- **M2**：外壳 B（纯 Python API 自治循环 + AndroidWorld / OSWorld 评测适配器）。
- **M3**：硬件 HAL 演进（Hybrid / ESP32 USB-HID + UVC 采集驱动实现同一 `DeviceDriver` 接口，上层零改动）。
