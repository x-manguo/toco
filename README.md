# Toco

**Toco** 是一款面向真实安卓手机与基准评测的移动 GUI 智能体工程框架。当前为 **M0 最小可运行闭环**（Shell A：Antigravity MCP 插件 + Gemini Decision-1 `d1_expand_v2_guarded` 高精度定位 + 局域网剪贴板桥接 + ADB HAL）。

架构导览详见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 快速开始

### 1. 安装依赖（`uv`）

```bash
cd /path/to/toco
uv sync --extra dev
```

### 2. 配置本地密钥（不入 Git）

复制模板并设置仅本人可读权限：

```bash
cp .env.example .env.local
chmod 600 .env.local
```

在 `.env.local` 中填入 `GEMINI_API_KEY`（以及可选的 `TOCO_ADB_SERIAL`、`TOCO_BRIDGE_ENDPOINT`、`TOCO_BRIDGE_TOKEN`）。

> 若在本开发机同级探索目录已存在 `../benchmark/v3/.env.local` 或 `../experiments/clipboard_latency/.private/token`，Toco 会在本地缺少配置时自动回退读取（仅驻留内存，绝不打印或写入日志）。

### 3. 运行健康自检与无损截屏观察

```bash
# 检查 ADB 设备绑定、内置物理屏、剪贴板桥接、Gemini 密钥与数据库
uv run toco doctor

# 可选：额外发起一次 Gemini Decision-1 连通性测试
uv run toco doctor --probe-gemini

# 管理手机端局域网剪贴板桥接服务（用于 Gboard 剪贴板输入）
uv run toco bridge sync-token
uv run toco bridge start
uv run toco bridge status

# 无损截屏一次、写入 SQLite WAL RunRecord 并导出离线 HTML 报告
uv run toco observe --export-html data/latest_report.html

# 渐进式查看 RunRecord 树状日志
uv run toco inspect latest --mode children
```

### 4. 运行单元测试

```bash
uv run pytest -v
```

## 接入 Antigravity（Shell A 项目级插件）

插件直接安装在当前项目目录下：[`toco/.agents/plugins/toco/`](.agents/plugins/toco/)（**不安装到全局 `~/.gemini/config/plugins/`**）。在 Antigravity 中打开 `toco/` 目录即可按项目级自动发现加载，包含：
- `plugin.json`：插件清单
- `mcp_config.json`：Stdio 启动 `uv --directory /path/to/toco run toco-mcp`
- `rules/AGENTS.md`：L3 工具分层与渐进取证规范
- `skills/toco-android/SKILL.md`：A3 视觉描述、弹窗自治与异常处理指南
- `agents/toco-operator.md`：L2 手机执行专员子智能体定义

### 已暴露的 MCP 工具一览

| 分类 | 工具 | 说明 |
|---|---|---|
| 健康检查 | `doctor` | 检查 ADB/Pixel 绑定、剪贴板桥接、密钥与本地存储 |
| 屏幕与定位 | `observe`, `crop_zoom`, `locate` | 只读截屏、局部高清放大、不点击纯定位（返回十字预览图） |
| 设备操控 | `tap`, `long_press`, `swipe`, `type_text`, `press_key`, `wait` | 高内聚自可靠动作；`type_text` 显式暴露 `method="gboard_chip"\|"clipboard_ctrl_v"\|"typing"` |
| 流式触控 | `touch_down`, `touch_move`, `move_until`, `touch_up` | 连续按压不松手 + Decision-1 区间二分闭环对齐（支持 `release=False` 停顿复核与 TTL 自动抬起） |
| 人工协同 | `need_human` | 密码/验证码/人机校验/支付时挂起并保存 `TaskState` |
| 日志与知识 | `inspect_run`, `view_image`, `build_collage`, `read_roadbook`, `note` | 文件夹式渐进审计、产物看图、关键帧拼图、按需路书与轻量便签 |

## 目录结构

```text
toco/
├── src/toco/
│   ├── config.py             # 配置与零泄漏密钥解析
│   ├── core/                 # ResultEnvelope, Locator/A3Spec, 0..1000 权威坐标换算
│   ├── devices/              # DeviceDriver HAL + flock DeviceGate
│   │   └── adb/              # ★ 唯一允许调用 adb 的目录（AdbDriver + ClipboardBridgeClient）
│   ├── models/               # Gemini Decisions API 网关（平滑限流 + 抖动重试）
│   ├── storage/              # SQLite WAL RunRecord 树 + SHA256 MediaStore + HTML 报告
│   ├── tools/                # Decision-1 定位、文本输入注册表、动作/只读工具、钩子占位
│   ├── runtime/              # TocoRuntime 装配、doctor、预算与死循环指纹检测
│   └── hosts/                # Stdio MCP Server (toco-mcp) 与 CLI (toco)
├── .agents/plugins/toco/     # 外壳 A 项目级 Antigravity 原生插件包
├── knowledge_base/           # 三级路书（shipped / local / local/pending）
└── tests/                    # 单元、架构边界守卫与 MCP 冒烟测试
```
