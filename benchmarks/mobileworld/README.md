# Toco × MobileWorld 评测适配器说明

> **定位说明（薄外壳 / Adapter）**：本目录（`benchmarks/mobileworld/`）是 **Toco** 面向 [Tongyi-MAI/MobileWorld](https://github.com/Tongyi-MAI/MobileWorld) 官方评测工具（`mw eval`）编写的**零侵入薄外壳适配器**。Toco 的真正本体是面向实体安卓手机的纯视觉 MCP 插件与运行时框架（`src/toco/` + `.agents/plugins/toco/`）；本适配器仅负责将 Toco 的纯视觉操控原语与本地只读工具桥接到 MobileWorld 的 `JSONAction` 接口，不修改核心框架与上游评测代码。

---

## 一、核心设计与能力边界

- **100% 纯视觉输入与单步单动作**：仅接收模拟器屏幕截图，不读取 Android 无障碍树（A11y XML），不启用 Shell / ADB 辅助工具，每次模型决策严格映射为单个官方 `JSONAction`。
- **零应用知识卡片（Zero App Knowledge Cards）**：默认不加载任何外部 App 知识卡片（保持 `TOCO_MW_ROADBOOK_DIR` 未设置）。
- **视觉上下文滑窗**：默认保留最近 **6 张**全分辨率无损主截图（`TOCO_MW_KEEP_RECENT_IMAGES=6`）+ 独立 **2 槽**只读放大图，早期截图可通过 `view_image` 按需无损召回。
- **本地只读辅助工具**：
  - `crop_zoom` + `coord_frame`：无损局部高清放大，并支持在放大图局部 `[0..1000]` 空间直接点击映射回全屏坐标；
  - `view_image`：按 `media_id` 重新加载任意历史无损截图；
  - `run_python`：纯内存隔离 Python 沙盒，用于算术/日期/像素采样（**无手机文件系统、无 `open()`/`os`/`subprocess`/Shell 权限，且禁用宿主机墙钟**）。
  - 以上只读调用在单步 `predict()` 内执行（单步上限 6 次），不消耗设备操作步数。

---

## 二、环境准备与复现命令

### 2.1 基础环境

- **上游评测框架**：`Tongyi-MAI/MobileWorld`（`pr-80` 分支，Commit `5a3a3d8`，使用 `--mount-src` 挂载 `src/`）
- **官方容器镜像**：`ghcr.io/tongyi-mai/mobile_world:latest`
- **密钥配置**：准备包含 Vertex AI 凭证信息的 `keys.env`（`GOOGLE_APPLICATION_CREDENTIALS`、`GOOGLE_CLOUD_PROJECT`、`GOOGLE_CLOUD_LOCATION`；轻量档可选配 `GEMINI_DECISION_FREE_KEY` / `GEMINI_DECISION_PAID_KEY`），通过 `TOCO_KEYS_FILE` 指定。

### 2.2 启动 4 路并发评测容器

```bash
cd /path/to/MobileWorld
mw env run \
  --count 4 \
  --image ghcr.io/tongyi-mai/mobile_world:latest \
  --mount-src \
  --launch-interval 8
```

### 2.3 运行评测（两种主力配置）

#### 配置 A：旗舰单模型（`gemini-4-hydrogen`，无外置定位器）

```bash
export PYTHONPATH="/path/to/toco${PYTHONPATH:+:$PYTHONPATH}"
export TOCO_KEYS_FILE="/path/to/your/keys.env"
unset TOCO_VERTEX_SHARED_REQUEST_TYPE TOCO_MW_ROADBOOK_DIR

export TOCO_MW_DISABLE_DECISION_LOCATOR=1
export TOCO_MW_THINKING_LEVEL=MEDIUM
export TOCO_MW_KEEP_RECENT_IMAGES=6
export TOCO_MW_MODEL_PROFILE=auto          # gemini-4-hydrogen 自动映射默认极简配置
export TOCO_MW_ENABLE_USER_INTERACTION=0
export TOCO_MW_MAX_ATTEMPTS=10
export TOCO_MW_TIMEOUT_S=90

mw eval \
  --agent-type /path/to/toco/benchmarks/mobileworld/toco_mw_agent.py \
  --model-name gemini-4-hydrogen \
  --log-file-root ./runs/toco_hydrogen_117 \
  --max-round 50 \
  --step-wait-time 3 \
  --timeout 1800 \
  --max-concurrency 4 \
  --env-image ghcr.io/tongyi-mai/mobile_world:latest \
  --auto-retry 2 \
  --task ALL
```

#### 配置 B：轻量模型（`gemini-3.5-flash-lite + Decision-1` 可选定位辅助）

```bash
export PYTHONPATH="/path/to/toco${PYTHONPATH:+:$PYTHONPATH}"
export TOCO_KEYS_FILE="/path/to/your/keys.env"
unset TOCO_MW_ROADBOOK_DIR TOCO_MW_DISABLE_DECISION_LOCATOR

export TOCO_VERTEX_SHARED_REQUEST_TYPE=flex   # 如需标准低延迟 API 可取消设置
export TOCO_MW_THINKING_LEVEL=MEDIUM
export TOCO_MW_KEEP_RECENT_IMAGES=6
export TOCO_MW_MODEL_PROFILE=auto             # 自动启用轻量模型通用交互护栏与视觉变化反馈
export TOCO_MW_ENABLE_USER_INTERACTION=0
export TOCO_MW_MAX_ATTEMPTS=10
export TOCO_MW_TIMEOUT_S=180

mw eval \
  --agent-type /path/to/toco/benchmarks/mobileworld/toco_mw_agent.py \
  --model-name gemini-3.5-flash-lite \
  --log-file-root ./runs/toco_flash_lite_117 \
  --max-round 50 \
  --step-wait-time 3 \
  --timeout 2400 \
  --max-concurrency 4 \
  --env-image ghcr.io/tongyi-mai/mobile_world:latest \
  --auto-retry 2 \
  --task ALL
```

### 2.4 关键环境变量速查

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `TOCO_KEYS_FILE` | — | 本地密钥文件路径（仅内存读取，不写入日志） |
| `TOCO_MW_DISABLE_DECISION_LOCATOR` | `0` | 设 `1` 完全关闭外置 `Decision-1` 定位器与 `locate` 工具，由主模型直接输出归一化坐标 |
| `TOCO_MW_MODEL_PROFILE` | `auto` | `auto` 对旗舰模型使用默认极简配置，对 `flash-lite` 启用通用交互护栏与像素变化反馈；设 `none` 强制极简 |
| `TOCO_MW_THINKING_LEVEL` | `MEDIUM` | 推理思考深度（`LOW` / `MEDIUM` / `HIGH`） |
| `TOCO_MW_KEEP_RECENT_IMAGES` | `6` | 滑动窗口保留的最近无损主截图数量（另有独立 2 槽存放只读放大图） |
| `TOCO_MW_ENABLE_USER_INTERACTION` | `0` | GUI-Only 评测保持 `0`（不暴露 `ask_user`） |
| `TOCO_VERTEX_SHARED_REQUEST_TYPE` | 未设置 | 可选设 `flex` 走 Vertex AI Flex PayGo（仅支持适用模型） |

---

## 三、薄外壳与真机本体的模块对照

| 维度 | Toco 真机本体（`src/toco/` + `.agents/plugins/toco/`） | MobileWorld 薄外壳（`benchmarks/mobileworld/`） |
|---|---|---|
| 运行形态 | Antigravity 项目级插件 + Stdio MCP Server（`toco-mcp`），支持真机流式触控与多智能体巡检 | 继承官方 `MCPAgent` 的单文件适配器 [toco_mw_agent.py](toco_mw_agent.py) |
| 复用核心 | `MediaStore` 无损存图、`crop_zoom` + `coord_frame` 坐标映射、纯内存 `run_python` 沙盒、`_compute_screen_change`、可选 `Decision-1` | **直接导入复用 `src/toco/` 核心实现** |
| 薄封装差异 | 真机走 Gboard 剪贴板胶囊输入、物理/硬件触控驱动、敏感节点 `need_human` 人工挂起 | 将动作 1:1 映射为官方 `JSONAction`（`click` / `drag` / `input_text` / `open_app` / `finished` / `answer`） |
