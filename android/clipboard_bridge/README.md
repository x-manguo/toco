# Toco LAN Clipboard Bridge App (`dev.autophone.clipboardbridge`)

轻量级安卓后台前台服务，通过局域网 HTTP（端口 `8765` + Bearer Token）写入 Android 系统剪贴板（`ClipboardManager.setPrimaryClip`），无需替换默认输入法（保持 Gboard），无需开启无障碍权限。

## 协议接口

- `GET /health`：无需鉴权，返回 `{"ok": true, "backend": "clipboard-bridge-lab"}`
- `POST /clipboard/set`（需 `Authorization: Bearer <token>`）：请求体 `{"id": "...", "text": "..."}`，主线程调用 `setPrimaryClip` 后返回单调时间戳与长度
- `PUT /files/<name>` / `GET /files/<name>`（需鉴权）：单文件上限 2 MiB，存于 App 私有目录 `files/exchange/`

## 常用操作（通过 `toco` CLI）

```bash
# 查看桥接状态
uv run toco bridge status

# 同步手机端配对 Token 到本地 .private/bridge_token（0600 权限，不打印密钥）
uv run toco bridge sync-token

# 启动 / 停止手机端桥接服务
uv run toco bridge start
uv run toco bridge stop
```
