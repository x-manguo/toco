# Toco ESP32-S3 双端 USB HID 固件说明文档（v0.3.0）

本固件运行于双 Type-C 接口的 **ESP32-S3-N16R8** 开发板（基于 **ESP-IDF `v5.4.5` + TinyUSB + NimBLE**），将单片机变成一块**零 ADB、即插即用的标准外接 USB HID 输入硬件**。

同一份二进制镜像通过 NVS 持久化 **双 Profile** 机制同时支持 **Android** 与 **iOS**：
- **Android Profile（`PID: 0x4001`）**：标准 `0x0D` 5 点绝对坐标电容触控屏 + 独立系统/多媒体控制键（不触发 Android 隐藏软键盘，支持单向息屏与严格幂等亮屏）。
- **iOS Profile（`PID: 0x4002`）**：标准三接口复合外设（Boot 键盘 + Boot 滚轮鼠标 + Consumer 多媒体控制），固件内置左上角绝对归零、限速微步防指针加速漂移与自然按压节奏（*注：目前已完成 USB 枚举、端点预算与原语发包验证，暂未在真机 iPhone 上跑端到端实测*）。

---

## 一、总体架构与分工设计

### 1.1 端到端物理硬件闭环拓扑

```mermaid
flowchart LR
    subgraph Host["Mac 宿主机 (toco.devices.hardware)"]
        UVC["UvcFrameGrabber (60fps 抓帧去黑边)"]
        Upper["上层 Agent / MCP / CLI"]
        Kin["Kinematics + CoordinateMapper"]
        Link["Esp32Link (UART 921600 / COBS+CRC16)"]

        UVC --> Upper --> Kin --> Link
    end

    ESP["ESP32-S3-N16R8 (双核固件 v0.3.0)"]
    Cap["HDMI 采集卡 (MS2130)"]

    subgraph Target["目标手机与扩展坞"]
        Hub["Type-C 扩展坞 (USB-A + HDMI + PD)"]
        Phone["Android / iOS 真机 (零 ADB)"]
        Hub <--> Phone
    end

    Link <==>|"USB-C #1: CH343 UART0 (仅连 Mac)"| ESP
    ESP ==>|"USB-C #2: 原生 USB OTG HID (仅连扩展坞)"| Hub
    Hub ==>|"HDMI 1080p@60Hz"| Cap
    Cap ==>|"USB 3.0 UVC 视频流"| UVC
```

### 1.2 ESP32-S3 双核固件内部任务架构

```mermaid
flowchart LR
    HostPort["Mac 宿主机 (CH343 UART0 921600bps)"]

    subgraph Core0["Core 0 · 通信与异步控制核"]
        Uart["uart_transport (COBS+CRC16 收发与回执)"]
        Nvs["NVS 配置 (usb_cfg / profile)"]
        Worker["usb_hid_worker (唤醒 / 系统键 / iOS 鼠标)"]
        Ble["ble_kbd_hid (NimBLE 兜底, 默认静默)"]

        Uart <-->|"GET / SET_PROFILE"| Nvs
        Uart <-->|"WAKE / ACTION / MOUSE / KEY"| Worker
        Uart -.->|"BLE_CTRL (按需)"| Ble
    end

    subgraph Core1["Core 1 · 200Hz 硬实时触控独占核"]
        Ring["512 帧无锁 Ring Buffer"]
        Player["touch_player (200Hz / 微颤 / 15s 看门狗 / 回 DONE)"]
        Ring --> Player
    end

    TinyUSB["TinyUSB OTG (HID_COUNT=3, 零 CDC)"]
    PhoneBus["手机 USB Host"]

    HostPort <==>|"指令帧 / ACK / DONE / EVENT"| Uart
    Uart -->|"TOUCH_STREAM"| Ring
    Nvs -.->|"开机装配双 Profile 描述符"| TinyUSB
    Worker -->|"Android ITF1 / iOS ITF0..2"| TinyUSB
    Player -->|"Android ITF0 0x0D 触控"| TinyUSB
    TinyUSB ==>|"USB HID 报文"| PhoneBus
    Ble -.->|"BLE 5.0 (默认关闭)"| PhoneBus
```

### 1.3 三个核心工程设计原则

1. **Klipper 式上下位机分工（聪明上位机 + 硬实时执行器）**
   - 所有非实时运动学规划（Minimum-Jerk 曲线、仿射变换、刹车式 `slow_drag` / `fast_fling`、双指缩放、坐标映射）全部留在宿主机 Python 层，调参数、换策略**无需重新烧录单片机**。
   - ESP32-S3 只负责微秒级精确回放、HOLDING 态本地微颤、USB 协议栈、15 秒看门狗与 `ABORT` 急停，固件精炼且长期稳定。
2. **双 USB 口物理隔离（严禁 OTG 口复用 CDC 串口）**
   - `UART` 口（CH343）只接 Mac，承载 `921600 bps` 控制指令与状态事件；`USB / OTG` 口只接手机扩展坞，纯粹作为标准 USB HID 外设出现。
   - 不在 OTG 口开 CDC 有两个硬原因：① 避免在手机端暴露无关虚拟串口或干扰 USB Suspend 休眠；② 节省 ESP32-S3 紧缺的 USB TX FIFO 硬件端点。
3. **双核物理隔离（Core 0 vs Core 1）**
   - Core 1 独占 200Hz（`5 ms/帧`）触控微帧播放与定时循环，不受 Core 0 上的串口突发包、NVS 操作或蓝牙射频中断抢占，实测触控帧抖动 `< 0.5 ms`。

---

## 二、单固件双 Profile USB HID 设计

### 2.1 开机加载与持久化切换流程

```mermaid
flowchart TB
    Boot["ESP32-S3 上电启动"] --> NvsInit["nvs_flash_init()"]
    NvsInit --> Load["读取 NVS usb_cfg/profile (默认 ANDROID)"]
    Load --> Check{"当前 Profile?"}
    Check -->|"0 = ANDROID"| Andr["装配 PID 0x4001 (2 HID 接口: 触控 + 系统/多媒体键)"]
    Check -->|"1 = IOS"| Ios["装配 PID 0x4002 (3 HID 接口: Boot键盘 + Boot鼠标 + Consumer)"]
    Andr --> Install["tinyusb_driver_install()"]
    Ios --> Install
    Install --> Ready["发 TOCO_EVT_BOOT_READY 正常运行"]

    HostCmd["上位机发 SET_PROFILE"] --> Same{"与当前一致?"}
    Same -->|"是"| NoOp["回 PROFILE_RSP (changed=0, rebooting=0)"]
    Same -->|"否"| Save["写 NVS -> 回 PROFILE_RSP -> 等 UART 发空 -> esp_restart() (~380ms)"]
    Save -.->|"重启以新 PID 枚举"| Boot
```

### 2.2 双 Profile 严格隔离对照表

两个 Profile 分配独立 `PID`（`0x4001` vs `0x4002`），防止主机或手机缓存旧描述符导致枚举错乱；两者配置描述符 `bmAttributes` 均开启 **`TUSB_DESC_CONFIG_ATT_REMOTE_WAKEUP`（`0xA0`）**，且覆盖掉 TinyUSB 默认的 `"Espressif"` / `"TinyUSB Device"` 字符串。

| 维度 | Profile A：`ANDROID`（`PID: 0x4001`） | Profile B：`IOS`（`PID: 0x4002`） |
| :--- | :--- | :--- |
| **外设形态** | 绝对坐标 5 点触控屏 + 系统/多媒体控制键 | 标准三接口复合键鼠（键盘 + 滚轮鼠标 + 多媒体） |
| **Interface 0** | `0x0D` Digitizer 触控屏（`EP 0x81`, `64B`, `2ms`, `Sub=0, Proto=0`） | 标准 Boot 键盘（`EP 0x81`, `8B`, `8ms`, `Sub=1, Proto=1`, 无 Report ID） |
| **Interface 1** | 系统控制 + 离散 8-bit Consumer（`EP 0x82`, `8B`, `8ms`, `Sub=0, Proto=0`） | 标准 Boot 鼠标 + 滚轮（`EP 0x82`, `8B`, `8ms`, `Sub=1, Proto=2`, 无 Report ID） |
| **Interface 2** | 无 | Consumer Control（`EP 0x83`, `8B`, `8ms`, `Sub=0, Proto=0`, 无 Report ID） |
| **ESP32-S3 TX FIFO 占用** | `EP0 + 2 IN = 3 / 5`（余量 2） | `EP0 + 3 IN = 4 / 5`（余量 1，安全不溢出） |
| **描述符禁区** | 严禁 `0x07` 键盘、`0x02` 鼠标与宽泛 `0x00..0x03FF` Consumer | 不暴露 `0x0D` 触控屏 |
| **越权指令防护** | 收到 `USB_MOUSE` / `USB_KEY_COMBO` / `MENU` 返回 `ERR_UNSUPPORTED` | 收到 `TOUCH_STREAM` / `BACK` / `POWER_MENU` 返回 `ERR_UNSUPPORTED` |

### 2.3 Android Profile 描述符关键约束

1. **ITF 0（54 字节单包原子多点触控）**：
   - `Report ID 1` 包含 5 个并行触点槽（每槽 `10 B`：`flags(tip/in_range) + contact_id + x(16b) + y(16b) + pressure + width + height + reserved`）+ `Scan Time (2 B, 100 us)` + `Contact Count (1 B)`，连同 1 字节 Report ID 共 **`54 字节 <= 64 字节`**（Full-Speed 单包上限，零拆包撕裂）。
   - `Report ID 2` 响应主机 `GET_REPORT(FEATURE)` 返回最大触点数 `5`。
   - 显式声明 `Unit (0x11 SI cm)`、`Unit Exponent (-2)` 与物理宽高，使 Linux `hid-multitouch` 计算出合法非零物理 `resolution` 并以 `INPUT_PROP_DIRECT` 挂载。
2. **ITF 1（防隐藏软键盘 + 防误判游戏手柄）**：
   - 严格不包含 `Usage Page 0x07`（普通键盘），且 `bInterfaceSubClass = 0, bInterfaceProtocol = 0`，Android EventHub 标记为 `KeyboardType = 1 (NON_ALPHABETIC)`，**绝不压制 Gboard 等系统软键盘**。
   - `Report ID 1`：`TUD_HID_REPORT_DESC_SYSTEM_CONTROL`（Array 编码 `1..3`：`0x01`=Power、`0x02`=Sleep、`0x03`=Wake、`0x00`=Release）。
   - `Report ID 2`：显式 **8 键离散位图**（`AC Home`、`AC Back`、`Vol+`、`Vol-`、`Mute`、`Play/Pause`、`Menu`、`AC Search`），规避 `Usage 0x00E0 (ABS_VOLUME)` 导致被 Android 误识别为 `JOYSTICK | DPAD`。

### 2.4 iOS Profile 指针与交互防漂移设计

iOS 外接鼠标自带非线性指针加速（单帧 `dx/dy` 越大放大倍率越高），固件在 `usb_touch_hid.c` 中内置 4 项应对机制：
1. **左上角绝对归零（`MOUSE_RESET`）**：连发 18 帧 `(-127, -127)`（间隔 `8 ms`），强制将光标顶死到物理左上角 `(0, 0)`，清零累计误差。
2. **限速微步插值（`MOUSE_MOVE`）**：将上位机总位移 `(dx, dy)` 拆分为多帧微步，默认每帧步长上限 **`±5`**（可配 `1..12`，间隔 `8 ms / 125 Hz`），把速度压在 iOS 加速曲线的低速线性区内；首尾 2 帧自动半速缓动，整数误差闭环累加，保证总位移与目标值零偏差。
3. **自然按压保持时长（`MOUSE_CLICK` / `KEY_COMBO`）**：未指定 `hold_ms` 时自动注入 `55~80 ms` 伪随机抖动，避免极短脉冲被系统忽略。
4. **滚轮优先与拖拽原语**：列表翻页优先走 `MOUSE_SCROLL`（平滑分段输出 `±1..±2` 滚轮脉冲），拉控制中心/边缘侧滑使用 `MOUSE_DRAG`（按下 → 微步移动 → 释放）。

### 2.5 双端统一动作映射表

| 上位机指令 | ANDROID Profile 底层执行 | IOS Profile 底层执行 |
| :--- | :--- | :--- |
| `USB_WAKE` / `ACTION(WAKE)` | `usb_ensure_bus_active()` → ITF1 SysCtrl **`0x03`** (45ms) → `0x00` | `usb_ensure_bus_active()` → ITF0 Boot Kbd **`Left Ctrl (mod=0x01)`** (45ms) → 全 0 |
| `ACTION(SLEEP)` | `usb_ensure_bus_active()` → ITF1 SysCtrl **`0x02`** (45ms) → `0x00`（单向息屏） | `usb_ensure_bus_active()` → ITF2 Consumer **`0x019E`** (45ms) → `0x0000`（单向锁屏） |
| `ACTION(HOME)` | ITF1 Consumer `AC Home (bit 0)` | ITF0 Boot Kbd **`Cmd + H`** (`mod=0x08, key=0x0B`) |
| `ACTION(BACK)` | ITF1 Consumer `AC Back (bit 1)` | 返回 `ERR_UNSUPPORTED`（上层走视觉点返回或边缘拖拽） |
| `ACTION(VOL_UP / VOL_DOWN)` | ITF1 Consumer `Vol+ / Vol-` | ITF2 Consumer `0x00E9 / 0x00EA` |
| `ACTION(MENU)` | 返回 `ERR_UNSUPPORTED` | ITF2 Consumer `0x0040`（Home 备用） |
| `TOUCH_STREAM` | Core 1 200Hz 播放至 ITF0 0x0D 触控屏 | 返回 `ERR_UNSUPPORTED` |
| `USB_MOUSE` / `USB_KEY_COMBO` | 返回 `ERR_UNSUPPORTED` | Worker 异步执行至 ITF1 鼠标 / ITF0 键盘 |

---

## 三、核心状态机与双层唤醒时序

### 3.1 触控播放状态机（流式按住与 15 秒安全看门狗）

```mermaid
stateDiagram-v2
    [*] --> IDLE: "上电初始化"
    IDLE --> PLAYING: "收到 TOUCH_STREAM 入队"
    PLAYING --> PLAYING: "按 dt_ms 以 200Hz 逐帧上报"
    PLAYING --> IDLE: "末帧 END_RELEASE (自动保证 Tip=0 并回 DONE)"
    PLAYING --> HOLDING: "末帧 END_HOLD (回 DONE 并保持按压)"
    HOLDING --> PLAYING: "收到后续 TOUCH_STREAM (touch_move / touch_up)"
    HOLDING --> HOLDING: "本地 125Hz 呼吸微颤 / TOUCH_KEEPALIVE 续租看门狗"
    HOLDING --> FAULT_RELEASING: "15s 看门狗超时 或 收到 ABORT"
    PLAYING --> FAULT_RELEASING: "收到 ABORT"
    FAULT_RELEASING --> IDLE: "3 帧压力衰减 + Tip=0 平滑抬指, 发 EVENT/DONE"
```

- **同步阻塞保证**：`DONE` 回执严格在**最后一帧物理送出 TinyUSB 后**才经 UART 发回，上位机收到 `DONE` 后直接从采集卡取图，不会拍到滑动半途残影。
- **永不“按死屏幕”**：`HOLDING` 态下宿主机进程若崩溃或拔线，15 秒硬件看门狗到期后自动执行 3 帧平滑收缩抬指并上报 `TOCO_EVT_WATCHDOG_RELEASED`；`ABORT` 会同步打断 `touch_player`、`usb_hid_worker` 和可选 BLE 队列并释放所有触点/鼠标键/键盘键。

### 3.2 物理层 + 协议层双层唤醒时序

```mermaid
sequenceDiagram
    participant Host as "Mac (Esp32Link)"
    participant ESP as "ESP32-S3 (usb_hid_worker)"
    participant Bus as "USB OTG 总线 (D+/D-)"
    participant Phone as "目标手机 (OS 输入子系统)"

    Note over Bus,Phone: "深度休眠时主机停止 SOF，触发 tud_suspend_cb(remote_wakeup_en)"
    Bus-->>ESP: "USB Suspend 事件"
    ESP-->>Host: "UART EVENT: USB_SUSPENDED (detail=rwu)"

    Host->>ESP: "USB_WAKE 或 USB_ACTION(WAKE)"
    ESP-->>Host: "ACK"

    alt 总线处于 Suspended 状态
        ESP->>Bus: "tud_remote_wakeup() 拉反向 K 状态 Resume"
        Bus->>Phone: "唤醒 USB Host 控制器并恢复 1ms SOF"
        Bus-->>ESP: "tud_resume_cb() (最多等 250ms + 20ms 裕量)"
        ESP-->>Host: "UART EVENT: USB_RESUMED"
    end

    alt ANDROID Profile (0x4001)
        ESP->>Phone: "ITF1 Report ID 1: 0x03 (45ms) -> 0x00 (KEY_WAKEUP)"
    else IOS Profile (0x4002)
        ESP->>Phone: "ITF0 Boot Kbd: Left Ctrl mod=0x01 (45ms) -> 0x00"
    end

    Phone-->>Phone: "幂等亮屏 (亮屏时误触无任何副作用)"
    ESP-->>Host: "DONE (elapsed_ms, 诊断位掩码 flags, rc=OK)"
```

---

## 四、串口通信协议（Toco Wire Protocol v1）与代码结构

### 4.1 帧格式

- **物理层**：`UART0`（`GPIO43 TX / GPIO44 RX`，板载 CH343），`921600 bps, 8N1`。
- **分帧与校验**：**COBS** 编码消除 payload 中的 `0x00`，单字节 `0x00` 定界（热插拔或丢字节后自动在下一帧对齐，固件零 `malloc`）；明文小端帧结构：

```text
+--------+----------+---------+-------------+------------------+----------+
| ver    | msg_type | seq     | payload_len | payload          | crc16    |
| 1 Byte | 1 Byte   | 2 Bytes | 2 Bytes     | N Bytes (<=1024) | 2 Bytes  |
+--------+----------+---------+-------------+------------------+----------+
  0x01     消息码     递增序号    负载长度       二进制载荷          CRC16-CCITT
```

### 4.2 消息码速查表

| 方向 | 码值 | 名称 | 核心用途与载荷说明 |
| :---: | :---: | :--- | :--- |
| → | `0x01` | `HELLO` | 握手查询固件版本、触点数、队列容量与当前 Profile |
| → | `0x02` | `STATUS` | 查询 USB 挂载/挂起/RWU 授权状态、BLE 状态、播放器状态与当前 Profile |
| → | `0x03` | `GET_PROFILE` | 查询当前持久化 OS Profile、VID/PID 与 USB 状态 |
| → | `0x04` | `SET_PROFILE` | `profile(1B: 0=ANDROID, 1=IOS)`；变更时写 NVS、回包并 `esp_restart()` |
| → | `0x10` | `TOUCH_STREAM` | Android 多点触控微帧流（`end_mode \| ttl_ms \| frame_count \| frames...`，每触点 9B） |
| → | `0x11` | `TOUCH_KEEPALIVE` | `ttl_ms(2B)`，续租 `HOLDING` 态硬件看门狗 |
| → | `0x12` | `USB_WAKE` | 双端统一幂等唤醒（兼容入口，走 `USB_ACTION(WAKE)`） |
| → | `0x13` | `USB_ACTION` | `action(1B)`：`1=WAKE, 2=SLEEP, 3=HOME, 4=BACK, 5=VOL+, 6=VOL-, 7=PWR_MENU, 8=MENU` |
| → | `0x14` | `USB_MOUSE` | 仅 iOS：`1=RESET, 2=MOVE, 3=CLICK, 4=SCROLL, 5=DRAG, 6=BUTTON` |
| → | `0x15` | `USB_KEY_COMBO` | 仅 iOS：`modifier(1B) \| keycodes(6B) \| hold_ms(2B)` |
| → | `0x20` | `KEY_SEQ` | 可选 BLE 键盘时序包（仅按需连 BLE 时使用） |
| → | `0x21` | `BLE_CTRL` | 按需控制 BLE 状态（`STATUS / CONNECT / DISCONNECT / PAIRING / CLEAR_BONDS`） |
| → | `0x30` | `ABORT` | 急停：清空全部队列，立即释放触点、鼠标按键与键盘按键 |
| ← | `0x80` | `ACK` | 校验通过并已入队（附 `free_frames` 供背压流控） |
| ← | `0x81` | `HELLO_ACK` | 41B（向后兼容旧 40B，第 41 字节为 `os_profile`） |
| ← | `0x82` | `STATUS_RSP` | 13B（向后兼容旧 10B/12B，后 3 字节依次为 `usb_suspended, remote_wakeup_en, os_profile`） |
| ← | `0x83` | `PROFILE_RSP` | 10B：`profile \| mounted \| suspended \| rwu \| vid(2B) \| pid(2B) \| changed \| rebooting` |
| ← | `0x88` | `DONE` | 动作物理执行完毕回执（`elapsed_ms`, `frames_played/flags`, `final_state/rc`） |
| ← | `0x8E` | `ERR` | 错误码：`CRC_BAD / BAD_FORMAT / QUEUE_FULL / USB_NOT_MOUNTED / BLE_NOT_CONNECTED / INVALID_STATE / UNSUPPORTED` |
| ← | `0x8F` | `EVENT` | 异步事件：`BOOT_READY / WATCHDOG_RELEASED / USB_MOUNTED / USB_UNMOUNTED / BLE_* / USB_SUSPENDED / USB_RESUMED` |

### 4.3 固件工程目录

```text
firmware/
├── CMakeLists.txt
├── sdkconfig.defaults             # 16MB QIO, 1000Hz Tick, CONSOLE_NONE, TINYUSB_HID_COUNT=3, CDC=0, DEBUG_LEVEL=0
├── personas/
│   ├── generic_open_hid.yaml      # 开源通用 USB HID 身份配置 (VID 0x1209)
│   └── *.yaml                     # 可选自定义外设参数配置
├── tools/
│   └── gen_persona.py             # YAML -> generated_persona.h 代码生成器
└── main/
    ├── app_main.c                 # 初始化 NVS -> UART0 -> USB HID -> Core1 TouchPlayer -> 静默 BLE
    ├── generated_persona.h        # 编译期宏与双 Profile PID/元数据定义
    ├── wire_proto.h / .c          # COBS + CRC16-CCITT 编解码与协议枚举
    ├── uart_transport.h / .c      # Core 0: UART0 驱动、指令路由与 Profile 切换重启
    ├── touch_player.h / .c        # Core 1: 512 帧环形缓冲、200Hz 回放、HOLDING 微颤、15s 看门狗
    ├── usb_touch_hid.h / .c       # 双 Profile 描述符、NVS 读写、双层唤醒、异步 Worker 与 iOS 微步鼠标引擎
    └── ble_kbd_hid.h / .c         # Core 0: 可选 NimBLE 键盘（上电静默 IDLE，按需启用）
```

---

## 五、编译、烧录与真机自检

### 5.1 物理接线（务必核对两个 Type-C 口）

- 开发板 **`UART / COM` 口**（CH343 串口）→ 插 **Mac 宿主机**（烧录 + 运行期二进制指令）。
- 开发板 **`USB / OTG` 口**（ESP32-S3 原生 PHY）→ 插 **手机扩展坞 USB-A 口**。

### 5.2 编译与烧录（macOS + ESP-IDF `v5.4.5`）

```bash
# 1. 激活 ESP-IDF 环境
. ~/esp/esp-idf/export.sh

# 2. 进入固件目录（如修改过 sdkconfig.defaults，请先 rm -f sdkconfig 再 set-target）
cd firmware
idf.py build

# 3. 确认 CH343 串口号并高速烧录（刷写前确认无占用进程）
ls /dev/cu.usbmodem*
idf.py -p /dev/cu.usbmodem5CF90752061 -b 460800 flash
```

> 若偶发 `Failed to connect`：按住板子 `BOOT (IO0)` → 短按 `RST (EN)` → 松开 `BOOT` → 重新执行 `flash`，完成后按一次 `RST`。

### 5.3 宿主机 CLI 常用指令（`toco-hw`）

在 `toco-decision2-lab` 根目录执行（注意保留 `PYTHONPATH=src`）：

```bash
# 1. 一键体检（串口握手、当前 Profile/VID/PID、USB 挂载与挂起态、UVC 抓帧）
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli doctor

# 2. 查看与切换双端 Profile（自动写 NVS 并等待重启重枚举完成）
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli profile get
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli profile ios
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli profile android

# 3. 双端统一唤醒、单向息屏与系统键
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli wake
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli sleep
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli action home
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli action back

# 4. Android 触控动作冒烟（归一化坐标 0..1000）
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli tap 500 500
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli swipe 500 720 500 320 --speed slow_drag
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli pinch out --x 500 --y 500

# 5. iOS Profile 键鼠原语（需先切换至 ios Profile）
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli mouse reset
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli mouse move --dx 120 --dy 200 --max-step 5
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli mouse click
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli mouse scroll --vertical -8
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli key-combo --mod 0x08 --key 0x0B  # Cmd+H

# 6. 紧急释放全部触点与按键
PYTHONPATH=src .venv/bin/python -m toco.devices.hardware.cli abort
```

### 5.4 已完成真机验收数据摘要（Pixel 8a + 绿联 CM818 + MS2130）

- **Android Profile（`PID: 0x4001`）**：`attributes=0xA0`（Remote Wakeup 开启）；双接口 `SubClass=0/Protocol=0`；触控 `DIRECT` 且 Gboard 中文软键盘正常弹出；单向 `SLEEP`（`45 ms`）进 `Dozing`；纯 USB `WAKE`（`45 ms`）采集卡 **`475.0 ms`** 出亮屏帧（5.5 分钟息屏静置后 **`529.7 ms`** 唤醒并 60 ms 恢复触控）；亮屏连发 3 次 `WAKE` 画面像素差异 **`0.0`**。
- **iOS Profile（`PID: 0x4002`）**：`set_profile(IOS)` 持久化重启耗时 **`381.9 ms`**；Linux USB Host 实证三接口（`Boot Keyboard` + `Boot Mouse` + `Consumer`，`bInterval=8ms`，`EP 0x81/0x82/0x83`）全部正常打开、零 TX FIFO 报错；`mouse_reset`（18 帧 `151 ms`）、`mouse_move(60, 40)`（15 微步 `124 ms`）、`Left Ctrl` 唤醒（`45 ms`）均正常发包；切回 Android 耗时 **`376.3 ms`** 且触控即刻恢复。

---

## 六、实战踩坑与避雷录（从 v0.1 到 v0.3 真实排障记录）

以下 11 条全部是在 ESP32-S3 真机联调与升级过程中实际踩过、已定位根因并固化到代码中的硬件与系统级坑点，按层次归类供复刻和排障速查：

### A. 串口、烧录与配置构建坑

| # | 踩坑现象 | 底层根因 | 代码级最终解法 |
| :---: | :--- | :--- | :--- |
| **1** | 开启 `CONFIG_ESP_CONSOLE_NONE=y` 静音启动日志后，`UART0` 完全收不到任何回包 | 关闭默认控制台后，ESP-IDF 启动代码不再自动把 `UART_NUM_0` 绑定到物理引脚矩阵 | 在 `uart_transport.c` 中显式调用 `uart_set_pin(UART_NUM_0, GPIO_NUM_43, GPIO_NUM_44, ...)` |
| **2** | macOS 每次用 `pyserial` 打开串口，ESP32-S3 就立刻重启断连 | 若打开后逐个修改 `dtr=False` / `rts=False`，中间瞬间形成 `(DTR=0, RTS=1)` 触发 CH343 自动下载电路拉低 `EN` 脚 | 在 `esp32_link.py` 打开串口时保持默认 `DTR=True, RTS=True`，不再单独翻转流控脚 |
| **3** | 刚执行完 `idf.py flash`（`hard_reset`）后 `1.5s` 内立刻发 `GET_PROFILE` 超时 | 刚硬复位后 CH343/固件尚在启动窗口期，或首帧撞上复位瞬态 | 烧录后留足约 `2s` 启动间隔（或等待 `TOCO_EVT_BOOT_READY` 事件）再握手 |
| **4** | 改了 `sdkconfig.defaults`（如 `TINYUSB_HID_COUNT=3`），但编出来的固件仍按旧配置 `1` 运行 | 工程目录下已存在 `sdkconfig` 时，`idf.py build` 不会自动用 `sdkconfig.defaults` 覆盖它；此外 `CONFIG_TINYUSB_DEBUG_LEVEL=1` 会在异常时通过 `esp_rom_printf` 往 UART0 打杂讯 | 同步更新 `sdkconfig`（或删掉 `sdkconfig` 重跑 `reconfigure`），并将 `CONFIG_TINYUSB_DEBUG_LEVEL=0` 写死静音 |

### B. USB HID 描述符与内核驱动坑

| # | 踩坑现象 | 底层根因 | 代码级最终解法 |
| :---: | :--- | :--- | :--- |
| **5** | Android 接口 1 使用 TinyUSB 通用 `TUD_HID_REPORT_DESC_CONSUMER` 后，系统将外设误判成 **`JOYSTICK \| DPAD`** | 通用宏声明了宽泛的 `0x00..0x03FF` 区间，其中 `0x00E0 (Volume)` 被 Linux `hid-input` 映射为 `ABS_VOLUME` 轴，触发 Android EventHub 贴上游戏手柄与方向键标签 | Android 接口 1 改用显式 **8 键离散位图**（只枚举 `Home/Back/Vol±/Mute/Play/Menu/Search`），实测 `dumpsys input` 彻底清零 `JOYSTICK` 与 `DPAD` |
| **6** | Android 端只要描述符中出现键盘集合，点击输入框就不再弹出软键盘 | Android EventHub 一旦检测到 `Usage Page 0x07` 字母键，会打上 `INPUT_DEVICE_CLASS_ALPHAKEY` 并默认隐藏屏幕软键盘 | Android Profile 严禁包含 `0x07` 键盘集合，且接口 1 严格设置 `SubClass=0, Protocol=0`，将 `KeyboardType` 锁定为 `1 (NON_ALPHABETIC)` |
| **7** | `System Control 0x83` 唤醒编码写错会导致“唤醒变锁屏” | TinyUSB `TUD_HID_REPORT_DESC_SYSTEM_CONTROL` 是 **Array 编码**（值域 `1..3`：`1=Power, 2=Sleep, 3=Wake`），唤醒必须发 **`0x03`** 而非 Usage ID `0x83`；若在 Bitmap 描述符下误发 `0x83` 会命中 bit 0（`0x81 Power Down`）直接锁屏 | 统一使用 TinyUSB 标准 Array 宏，并在 `usb_touch_hid.c` 明确常量注释：`WAKE=0x03`、`SLEEP=0x02`、`RELEASE=0x00` |
| **8** | `TUD_HID_REPORT_DESC_MOUSE()` 实为 **5 字节**报文而非 4 字节 | TinyUSB 官方鼠标宏末尾额外包含 1 字节水平滚轮 `AC Pan`（`buttons, dx, dy, wheel, pan`）；若按常见 4 字节发包会被主机丢弃或错位 | 统一使用 `tud_hid_n_mouse_report()` 发送完整 5 字节，并检查 `tud_hid_n_get_protocol()` 在 Boot 模式下自动兼容 3 字节 |
| **9** | 触控抬指若只发 `Contact Count = 0`，手指会“粘”在屏幕上不松开 | Linux `hid-multitouch` 驱动要求见到原触点槽位出现 `Tip Switch = 0` 且 `Contact Count > 0` 才会发射 `ABS_MT_TRACKING_ID = -1` 抬指事件 | `perform_graceful_release()` 与 `KinematicsEngine` 严格保证末帧带 `count > 0, tip = 0`；并保持整包 `54 B <= 64 B` 单包上限 |

### C. 手机系统交互与休眠实测坑

| # | 踩坑现象 | 底层根因 | 代码级最终解法 |
| :---: | :--- | :--- | :--- |
| **10** | 外接触控屏上全面屏侧滑返回失灵，且常规列表滑动总是“刹不住车” | Android 17 外接镜像屏视口（`VIEWPORT_EXTERNAL`）下 `EdgeBackGestureHandler` 拒绝处理边缘手势；等速滑动抬手瞬间末速度过高触发惯性 Fling 过冲 | 手机切换为原生**三按钮导航**（或直接走 ITF1 USB `BACK / HOME`）；默认滑动改用末端减速至 0 的刹车式 `slow_drag`，仅显式需求才用 `fast_fling` |
| **11** | 桌面扩展坞拓扑息屏 5.5 分钟全程未触发 `USB Suspend`，且从 AOD 唤醒后 `0.6s` 内首点偶发无响应 | ① 带 PD 旁路供电 + HDMI 持续输出 AOD 时，Pixel 8a 主机不挂起 USB 总线（`usb_suspended=False`），想验证物理层 `tud_remote_wakeup()` 需拔掉供电/HDMI 直连；② 刚从 AOD 唤醒瞬间，Android `Touch Input Mapper` 需要约 `0.8~1.2s` 从 `DISABLED` 切回 `DIRECT` 激活外部视口 | 明确区分「常供电桌面拓扑（总线不睡、固定 `~0.5s` 亮屏）」与「无供电直连深度休眠」的测试条件；在唤醒后留出 `~1.0s` 视口激活裕量再发首次触控 |
