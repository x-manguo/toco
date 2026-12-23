# 零 ADB 专题 02 · ESP32-S3 双端 USB HID 固件与真机 Bring-up

> **Language**: [English](../../en/zero-adb-hardware/02-esp32-s3-firmware-guide.md) | **简体中文**

> 本篇专注于**如何用一块普通 ESP32-S3-N16R8 双 USB 开发板，从零实现一台即插即用、200Hz 硬实时、单固件通过 NVS 双 Profile 同时兼容 Android 外接触控屏与 iOS 复合键鼠的标准 USB HID 外设**（代码位于 `firmware/`，提供开源标准身份 `firmware/personas/generic_open_hid.yaml`）。

---

## 一、总体架构与 Klipper 式上下位机分工

借鉴 3D 打印界经典的 **Klipper** 架构，我们把「非实时轨迹规划」和「硬实时微帧执行」彻底切开：

```mermaid
flowchart LR
    subgraph Host["宿主机 (Mac Python / toco.devices.hardware)"]
        UVC["UvcFrameGrabber (标准 UVC 60fps 抓帧)"]
        Upper["上层 Agent / MCP / CLI"]
        Kin["Kinematics + CoordinateMapper"]
        Link["Esp32Link (UART 921600 / COBS+CRC16)"]

        UVC --> Upper --> Kin --> Link
    end

    ESP["ESP32-S3-N16R8 (双核固件 v0.3.0)"]
    Cap["标准 HDMI-UVC 采集卡"]

    subgraph Phone["受控手机与扩展坞"]
        Hub["Type-C 扩展坞 (USB-A + HDMI + PD)"]
        Dev["Android / iOS 真机 (零 ADB)"]
        Hub <--> Dev
    end

    Link <==>|"USB-C #1: CH343 UART0 (仅接 Mac)"| ESP
    ESP ==>|"USB-C #2: 原生 USB OTG HID (仅接扩展坞)"| Hub
    Hub ==>|"HDMI 1080p@60Hz"| Cap
    Cap ==>|"USB 3.0 UVC 视频流"| UVC
```

```mermaid
flowchart LR
    HostPort["Mac 宿主机 (CH343 UART0)"]

    subgraph Core0["Core 0 · 协议与异步控制核"]
        Uart["uart_transport (COBS+CRC16 收发与回执)"]
        Nvs["NVS 持久化 (usb_cfg / profile)"]
        Worker["usb_hid_worker (唤醒 / 系统键 / iOS 鼠标)"]
        Ble["ble_kbd_hid (NimBLE 兜底, 默认静默)"]
        Uart <--> Nvs
        Uart <--> Worker
        Uart -.-> Ble
    end

    subgraph Core1["Core 1 · 200Hz 硬实时触控核"]
        Ring["512 帧无锁 Ring Buffer"]
        Player["touch_player (200Hz / 微颤 / 15s 看门狗)"]
        Ring --> Player
    end

    Tusb["TinyUSB OTG (HID_COUNT=3, 零 CDC)"]
    DevBus["手机 USB Host"]

    HostPort <==> Uart
    Uart --> Ring
    Nvs -.->|"开机装配描述符"| Tusb
    Worker --> Tusb
    Player --> Tusb
    Tusb ==> DevBus
    Ble -.-> DevBus
```

- **为什么双 USB 物理隔离**：`UART` 口连 Mac 跑二进制控制流，`OTG` 口连手机扩展坞只暴露纯净 USB HID 接口（`CONFIG_TINYUSB_CDC_COUNT=0`），既不会在手机端挂出无关串口干扰休眠，也保住了 ESP32-S3 宝贵的 5 个 USB TX FIFO 硬件额度。
- **为什么双核隔离**：Core 1 独占 200Hz（`5 ms/帧`）触控播放与 `esp_timer` 定时，彻底隔绝 Core 0 串口收发和无线射频中断，实测触控帧抖动 **`< 0.5 ms`**。
- **为什么不用胖固件**：所有手势曲线和参数都在 Python 侧实时编译为极紧凑的微帧序列（每个触点仅 `9 B`，一次 500ms 滑动约 `1.2 KB`，`921600 bps` 串口 `13 ms` 传完），调算法零重烧成本。

---

## 二、单固件双 Profile（Android / iOS）严格隔离设计

开机在 `tinyusb_driver_install()` 之前，固件从 NVS（`"usb_cfg"/"profile"`）读取当前生效的操作系统 Profile，动态装载不同的 `PID` 与 HID 描述符集合，防止主机/手机缓存旧描述符引发枚举异常；两个 Profile 均开启 **`Remote Wakeup`（`bmAttributes = 0xA0`）**。

```mermaid
flowchart LR
    Boot["上电初始化 NVS"] --> Read["读取 usb_cfg/profile (默认 ANDROID)"]
    Read --> Branch{"当前 Profile?"}
    Branch -->|"ANDROID (PID 0x4001)"| A["2 HID 接口: 0x0D 多点触控 + 系统/离散 Consumer 键"]
    Branch -->|"IOS (PID 0x4002)"| B["3 HID 接口: Boot 键盘 + Boot 滚轮鼠标 + Consumer"]
    A --> Run["TinyUSB 启动并上报 BOOT_READY"]
    B --> Run
    Switch["上位机发 SET_PROFILE"] --> Persist["写 NVS -> 回 PROFILE_RSP -> esp_restart() (~380ms 新 PID 重枚举)"]
    Persist -.-> Boot
```

### 2.1 Android Profile（`PID: 0x4001`，2 个 HID 接口，占 2 个 IN 端点）

1. **Interface 0（54 字节原子多点触控屏）**：
   - 标准 `Usage Page (0x0D Digitizers)` → `Usage (0x04 Touch Screen)`，5 个并发触点槽 + `Scan Time (100 µs)` + `Contact Count` + `Report ID` = **`54 B ≤ 64 B`** 单包原子上报；正确响应 `GET_REPORT (Feature 0x55 Contact Count Maximum)`；显式声明 `SI cm` 物理宽高确保内核算出合法非零 `resolution`，以 `INPUT_PROP_DIRECT` 绝对坐标屏挂载。
2. **Interface 1（系统控制 + 离散 8-bit Consumer 键）**：
   - 严禁出现 `Usage Page 0x07`（普通键盘），且 `SubClass=0, Protocol=0`，Android 标记为 `KeyboardType=1 (NON_ALPHABETIC)`，**绝不隐藏 Gboard 软键盘**。
   - **Report ID 1（System Control）**：采用 TinyUSB Array 编码（`0x03` 幂等亮屏、`0x02` 单向息屏、`0x00` 释放），Pixel 8a 实测单线 USB `45 ms` 发包、采集卡 **`475 ms`** 出亮屏帧（5.5 分钟息屏后 **`529.7 ms`** 唤醒），亮屏连发 3 次画面差异 **`0.0`**。
   - **Report ID 2（离散 8-bit Consumer 位图）**：仅列出 `Home / Back / Vol+ / Vol- / Mute / PlayPause / Menu / Search` 8 个独立位，彻底避开宽泛区间 `0x00..0x03FF` 引发的 `ABS_VOLUME` / `JOYSTICK` 误判。

### 2.2 iOS Profile（`PID: 0x4002`，3 个 HID 接口，占 3 个 IN 端点，统一 125 Hz / `8 ms`）

面向未来 iOS 接入（已通过 Linux USB Host 三接口全量枚举与发包校验，暂未上真机 iPhone 实测）：
- **Interface 0（Boot Keyboard）**：`Left Ctrl (0x01)` 幂等亮屏、`Cmd + H` 回主屏及任意组合键。
- **Interface 1（Boot Mouse + 滚轮）**：固件侧针对 iOS 非线性指针加速实现 **左上角 18 帧归零（`MOUSE_RESET`）**、**单帧上限 `±5` 限速微步插值 + 首尾缓动（`MOUSE_MOVE`）**、**`55~80 ms` 自然按压时长抖动**、以及 **平滑滚轮（`SCROLL`）与拖拽（`DRAG`）**。
- **Interface 2（Consumer Control）**：`0x019E (AL Terminal Lock)` 单向锁屏、`0x0040 (Menu)` 与音量控制。
- **跨端强隔离**：Android 模式下收到鼠标/组合键指令、或 iOS 模式下收到 `TOUCH_STREAM`/`BACK`，固件立即返回 `ERR_UNSUPPORTED`。

---

## 三、流式按住状态机与双层唤醒链路

```mermaid
stateDiagram-v2
    [*] --> IDLE: "初始化完成"
    IDLE --> PLAYING: "收到 TOUCH_STREAM"
    PLAYING --> IDLE: "END_RELEASE (末帧 Tip=0 后发 DONE)"
    PLAYING --> HOLDING: "END_HOLD (发 DONE 并维持按压)"
    HOLDING --> PLAYING: "后续 touch_move / touch_up"
    HOLDING --> HOLDING: "本地 125Hz 呼吸微颤 / TOUCH_KEEPALIVE 续租"
    HOLDING --> FAULT_RELEASING: "15s 看门狗超时 或 ABORT"
    PLAYING --> FAULT_RELEASING: "收到 ABORT"
    FAULT_RELEASING --> IDLE: "3 帧压力衰减 + Tip=0 抬指"
```

- **严格同步 `DONE`**：固件等到最后一帧物理送入 TinyUSB 端点后才返回 `DONE`，消除上位机截到滑动半途残影的问题。
- **双层休眠唤醒（`usb_ensure_bus_active`）**：监听 TinyUSB `tud_suspend_cb(remote_wakeup_en)` / `tud_resume_cb()` 并通过 UART0 实时上报事件；发送唤醒/息屏或 iOS 键鼠前若检测到总线挂起，自动先发物理层 `tud_remote_wakeup()` 等主机恢复 SOF 轮询（超时保护 `250 ms` + `20 ms` 恢复裕量），再发协议层按键（Android `0x03` / iOS `Left Ctrl`）。

---

## 四、编译烧录与常用 CLI

```bash
# 1. 使用开源通用配置生成头文件并编译烧录（ESP-IDF v5.4.5）
python3 firmware/tools/gen_persona.py firmware/personas/generic_open_hid.yaml
. ~/esp/esp-idf/export.sh
cd firmware && idf.py build && idf.py -p /dev/cu.usbmodem* -b 460800 flash

# 2. 宿主机自检、Profile 切换与动作测试
uv run toco-hw doctor
uv run toco-hw profile get               # 查看当前 Profile 与 VID/PID
uv run toco-hw profile ios               # 切换至 iOS (0x4002) 并等待重启就绪 (~380ms)
uv run toco-hw profile android           # 切回 Android (0x4001)
uv run toco-hw wake && uv run toco-hw sleep
```

完整串口二进制协议（COBS + CRC16-CCITT）与源码模块清单见仓库根目录 `firmware/README.md`。

---

## 五、全周期真机 Bring-up 踩坑录（11 条真实硬核避雷）

下面这些坑全部是在 ESP32-S3 + Pixel 8a 真机联调与双端升级期间亲手踩过并已在代码层解决的问题：

1. **关掉控制台日志后 `UART0` 彻底静默**
   - 配置 `CONFIG_ESP_CONSOLE_NONE=y` 消除文本日志对二进制协议的污染后，ESP-IDF 不再自动为 `UART_NUM_0` 映射引脚；必须在 `uart_transport.c` 中显式调用 `uart_set_pin(UART_NUM_0, GPIO_NUM_43, GPIO_NUM_44, ...)`。
2. **macOS `pyserial` 打开 CH343 串口瞬间重启 ESP32**
   - 单独修改 `dtr=False` / `rts=False` 会瞬间进入 `(DTR=0, RTS=1)` 触发自动下载复位电路拉低 `EN` 脚；打开串口时必须保持默认 `DTR=True, RTS=True`。
3. **修改 `sdkconfig.defaults` 但编译仍沿用旧 `sdkconfig`**
   - 升级到双 Profile 需要 `CONFIG_TINYUSB_HID_COUNT=3` 且 `CONFIG_TINYUSB_DEBUG_LEVEL=0`（防止 `esp_rom_printf` 往 UART0 吐调试字污染 COBS 帧）；若工程已有 `sdkconfig`，必须同步修改或删掉重跑 `reconfigure`。另外 ESP32-S3 只有 5 个 TX FIFO（EP0 + 4 IN），因此 OTG 口绝不可开 CDC。
4. **通用 Consumer 描述符把外设误判为 `JOYSTICK | DPAD`**
   - 无论是早期 BLE 还是后来 Android USB 接口 1，只要 Consumer Control 写成宽泛区间 `0x0000..0x03FF`，其中的 `0x00E0 (Volume)` 就会被 Linux/Android 映射成 `ABS_VOLUME` 并给设备贴上游戏手柄标签；改用显式 8 键离散位图后彻底干净。
5. **Android 描述符混入 `0x07` 键盘导致系统隐藏软键盘**
   - 任何 `Usage Page 0x07` 字母键都会触发 Android `ALPHAKEY` 标记进而收起 Gboard；Android Profile 必须彻底剥离 `0x07` 且保持接口 1 `SubClass=0, Protocol=0`。
6. **`System Control 0x83` 的 Array vs Bitmap 反向锁屏坑**
   - TinyUSB `TUD_HID_REPORT_DESC_SYSTEM_CONTROL` 采用 Array 编码（`1=Power, 2=Sleep, 3=Wake`），唤醒必须发 **`0x03`**；如果误把 `0x83` 直接当 Bitmap 发出会命中 bit 0（Power Down）把亮屏反向锁黑。
7. **TinyUSB `TUD_HID_REPORT_DESC_MOUSE()` 实际是 5 字节而非 4 字节**
   - 该宏末尾带有 1 字节水平滚轮 `AC Pan`；必须用 `tud_hid_n_mouse_report()` 发满 5 字节（并在主机切换 Boot Protocol 时回落为 3 字节）。
8. **Linux `hid-multitouch` 抬指不能直接发 `Contact Count = 0`**
   - 必须发送 `count > 0` 且对应槽位 `Tip Switch = 0` 的释放帧，内核才会产生 `ABS_MT_TRACKING_ID = -1` 干净抬指；同时整帧必须控制在 `54 B ≤ 64 B` 单包上限内。
9. **Android 17 外接镜像屏全面屏边缘手势失效**
   - 外接触控屏绑定外部视口时 `EdgeBackGestureHandler` 会丢弃边缘返回和底部上滑回桌面；解法是手机切原生**三按钮导航**，或直接走接口 1 的 USB Consumer `BACK / HOME`。
10. **均匀采样滑动必然触发 Android 惯性 Fling 过冲**
    - 等速滑动抬手末速度过高会让列表继续狂滚十几行；默认滑动改用 Minimum-Jerk 末端减速至 0 的刹车式 `slow_drag`，松手即停、零漂移。
11. **带 PD 供电 + HDMI 输出 AOD 不触发 USB Suspend，且唤醒瞬间外部触控需约 1s 激活**
    - 在带供电扩展坞 + HDMI 持续显示 AOD 的桌面拓扑下，Pixel 8a 静置 5.5 分钟总线全程保持活跃（`usb_suspended=False`），验证物理层 `tud_remote_wakeup()` 需断电/断 HDMI 直连；另外从 AOD 唤醒后，Android `Touch Input Mapper` 约需 `0.8~1.2s` 从 `DISABLED` 切回 `DIRECT`，唤醒后应留出视口激活时间再发首次触控。
