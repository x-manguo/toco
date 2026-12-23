# Zero-ADB Hardware 02 · ESP32-S3 Dual-OS USB HID Firmware & Bring-Up Guide

> **Language**: **English** | [简体中文](../../zh-CN/zero-adb-hardware/02-esp32-s3-firmware-guide.md)

> This guide details **how to turn an off-the-shelf ESP32-S3-N16R8 dual-USB development board into a plug-and-play, 200Hz hard-real-time standard USB HID peripheral—using a single firmware image with NVS-persisted dual profiles for both an Android external touchscreen and an iOS composite keyboard/mouse** (source lives under `firmware/`, shipping with the standard open-source HID descriptor config `firmware/personas/generic_open_hid.yaml`).

---

## 1. System Architecture & Klipper-Style Host/MCU Split

Inspired by the classic **Klipper** 3D-printer architecture, we strictly decouple "non-real-time trajectory planning" from "hard-real-time micro-frame playback":

```mermaid
flowchart LR
    subgraph Host["Host (Mac Python / toco.devices.hardware)"]
        UVC["UvcFrameGrabber (Std UVC 60fps Capture)"]
        Upper["Upper Agent / MCP / CLI"]
        Kin["Kinematics + CoordinateMapper"]
        Link["Esp32Link (UART 921600 / COBS+CRC16)"]

        UVC --> Upper --> Kin --> Link
    end

    ESP["ESP32-S3-N16R8 (Dual-Core Firmware v0.3.0)"]
    Cap["Standard HDMI-UVC Capture Card"]

    subgraph Phone["Target Phone & Hub"]
        Hub["USB-C Hub (USB-A + HDMI + PD)"]
        Dev["Android / iOS Device (Zero ADB)"]
        Hub <--> Dev
    end

    Link <==>|"USB-C #1: CH343 UART0 (Host Mac Only)"| ESP
    ESP ==>|"USB-C #2: Native USB OTG HID (Hub Only)"| Hub
    Hub ==>|"HDMI 1080p@60Hz"| Cap
    Cap ==>|"USB 3.0 UVC Video Stream"| UVC
```

```mermaid
flowchart LR
    HostPort["Host Mac (CH343 UART0)"]

    subgraph Core0["Core 0 · Protocol & Async Control Core"]
        Uart["uart_transport (COBS+CRC16 RX/TX & ACK)"]
        Nvs["NVS Storage (usb_cfg / profile)"]
        Worker["usb_hid_worker (Wake / Sys Keys / iOS Mouse)"]
        Ble["ble_kbd_hid (NimBLE Fallback, Silent by Default)"]
        Uart <--> Nvs
        Uart <--> Worker
        Uart -.-> Ble
    end

    subgraph Core1["Core 1 · 200Hz Hard-Real-Time Touch Core"]
        Ring["512-Frame Lock-Free Ring Buffer"]
        Player["touch_player (200Hz / Micro-Tremor / 15s Watchdog)"]
        Ring --> Player
    end

    Tusb["TinyUSB OTG (HID_COUNT=3, Zero CDC)"]
    DevBus["Phone USB Host"]

    HostPort <==> Uart
    Uart --> Ring
    Nvs -.->|"Assemble Descriptors at Boot"| Tusb
    Worker --> Tusb
    Player --> Tusb
    Tusb ==> DevBus
    Ble -.-> DevBus
```

- **Why dual-USB physical isolation**: The `UART` port talks binary control packets to the Mac, while the native `OTG` port attaches to the phone's hub exposing strictly pure USB HID interfaces (`CONFIG_TINYUSB_CDC_COUNT=0`). This avoids mounting extraneous serial ports that disrupt phone sleep states and preserves the ESP32-S3's scarce 5 hardware USB TX FIFOs.
- **Why dual-core isolation**: Core 1 is dedicated exclusively to 200Hz (`5 ms/frame`) touch playback and `esp_timer` pacing, completely isolated from Core 0 UART I/O and radio interrupts. Measured touch-frame jitter is **`< 0.5 ms`**.
- **Why thin firmware instead of fat firmware**: All gesture trajectories and timing curves are compiled on the fly in Python into compact micro-frame streams (just `9 B` per contact; a 500ms swipe is `~1.2 KB`, taking only `13 ms` over `921600 bps` UART). Iterating on kinematics requires zero firmware reflashing.

---

## 2. Single-Firmware Dual-Profile Isolation (Android / iOS)

At boot—prior to `tinyusb_driver_install()`—the firmware reads the active OS profile from NVS (`"usb_cfg"/"profile"`) and dynamically loads a distinct `PID` and HID descriptor set so host OS descriptor caches never collide. Both profiles enable **`Remote Wakeup` (`bmAttributes = 0xA0`)**.

```mermaid
flowchart LR
    Boot["Power-On Init NVS"] --> Read["Read usb_cfg/profile (Default: ANDROID)"]
    Read --> Branch{"Active Profile?"}
    Branch -->|"ANDROID (PID 0x4001)"| A["2 HID Interfaces: 0x0D Multitouch + Sys/Discrete Consumer Keys"]
    Branch -->|"IOS (PID 0x4002)"| B["3 HID Interfaces: Boot Keyboard + Boot Scroll Mouse + Consumer"]
    A --> Run["Start TinyUSB & Emit BOOT_READY"]
    B --> Run
    Switch["Host Sends SET_PROFILE"] --> Persist["Write NVS -> Reply PROFILE_RSP -> esp_restart() (~380ms Re-Enum New PID)"]
    Persist -.-> Boot
```

### 2.1 Android Profile (`PID: 0x4001`, 2 HID Interfaces, 2 IN Endpoints)

1. **Interface 0 (54-Byte Atomic Multitouch Screen)**:
   - Standard `Usage Page (0x0D Digitizers)` → `Usage (0x04 Touch Screen)` with 5 concurrent contact slots + `Scan Time (100 µs)` + `Contact Count` + `Report ID` = **`54 B ≤ 64 B`** atomic single-packet report. Properly answers `GET_REPORT (Feature 0x55 Contact Count Maximum)` and declares explicit `SI cm` physical dimensions so the kernel computes a valid non-zero `resolution` and mounts the device as an `INPUT_PROP_DIRECT` absolute touchscreen.
2. **Interface 1 (System Control + Discrete 8-Bit Consumer Keys)**:
   - Strictly excludes `Usage Page 0x07` (standard keyboard) and sets `SubClass=0, Protocol=0`, so Android tags it as `KeyboardType=1 (NON_ALPHABETIC)` and **never hides the Gboard soft keyboard**.
   - **Report ID 1 (System Control)**: Uses TinyUSB Array encoding (`0x03` idempotent wake, `0x02` one-way sleep, `0x00` release). On Pixel 8a over single-cable USB, dispatch takes `45 ms`, the capture card receives a lit frame in **`475 ms`** (**`529.7 ms`** after 5.5 minutes idle), and 3 consecutive wakes while lit produce **`0.0`** pixel diff.
   - **Report ID 2 (Discrete 8-Bit Consumer Bitmap)**: Explicitly enumerates only 8 individual bits (`Home / Back / Vol+ / Vol- / Mute / PlayPause / Menu / Search`), completely preventing the `ABS_VOLUME` / `JOYSTICK` misclassification triggered by broad `0x00..0x03FF` usage ranges.

### 2.2 iOS Profile (`PID: 0x4002`, 3 HID Interfaces, 3 IN Endpoints, Uniform 125 Hz / `8 ms`)

Built for upcoming iOS support (fully verified on a Linux USB Host for 3-interface enumeration and packet delivery; physical iPhone hardware testing pending):
- **Interface 0 (Boot Keyboard)**: `Left Ctrl (0x01)` for idempotent wake, `Cmd + H` for Home, and arbitrary key combinations.
- **Interface 1 (Boot Mouse + Scroll Wheel)**: Counteracts iOS nonlinear pointer acceleration directly in firmware with **18-frame top-left zeroing (`MOUSE_RESET`)**, **per-frame `±5` rate-limited micro-step interpolation with ease-in/ease-out (`MOUSE_MOVE`)**, **`55–80 ms` natural press-duration jitter**, and **smooth `SCROLL` and `DRAG`**.
- **Interface 2 (Consumer Control)**: `0x019E (AL Terminal Lock)` for one-way screen lock, `0x0040 (Menu)`, and volume keys.
- **Strict cross-OS isolation**: Sending mouse/shortcut commands in Android mode—or `TOUCH_STREAM`/`BACK` in iOS mode—immediately returns `ERR_UNSUPPORTED`.

---

## 3. Streaming Hold State Machine & Dual-Layer Wake Pipeline

```mermaid
stateDiagram-v2
    [*] --> IDLE: "Init Complete"
    IDLE --> PLAYING: "Receive TOUCH_STREAM"
    PLAYING --> IDLE: "END_RELEASE (Send DONE after final Tip=0 frame)"
    PLAYING --> HOLDING: "END_HOLD (Send DONE and maintain contact)"
    HOLDING --> PLAYING: "Subsequent touch_move / touch_up"
    HOLDING --> HOLDING: "Local 125Hz micro-tremor / TOUCH_KEEPALIVE lease"
    HOLDING --> FAULT_RELEASING: "15s Watchdog Timeout or ABORT"
    PLAYING --> FAULT_RELEASING: "Receive ABORT"
    FAULT_RELEASING --> IDLE: "3-frame pressure decay + Tip=0 release"
```

- **Strictly synchronous `DONE`**: The firmware waits until the final micro-frame is physically submitted to the TinyUSB endpoint before sending `DONE`, preventing the host from capturing mid-swipe motion blur.
- **Dual-layer suspend/resume (`usb_ensure_bus_active`)**: Monitors TinyUSB `tud_suspend_cb(remote_wakeup_en)` and `tud_resume_cb()`, streaming bus state events over UART0. Before transmitting wake/sleep or iOS HID packets, if the bus is suspended, the firmware automatically triggers physical-layer `tud_remote_wakeup()`, waits for host SOF polling to resume (`250 ms` timeout guard + `20 ms` settling margin), and then sends the protocol-layer key (Android `0x03` / iOS `Left Ctrl`).

---

## 4. Building, Flashing & Common CLI Commands

```bash
# 1. Generate headers from the open-source generic HID config, build, and flash (ESP-IDF v5.4.5)
python3 firmware/tools/gen_persona.py firmware/personas/generic_open_hid.yaml
. ~/esp/esp-idf/export.sh
cd firmware && idf.py build && idf.py -p /dev/cu.usbmodem* -b 460800 flash

# 2. Host diagnostics, profile switching, and wake/sleep tests
uv run toco-hw doctor
uv run toco-hw profile get               # Inspect active profile and VID/PID
uv run toco-hw profile ios               # Switch to iOS (0x4002) and wait for reboot (~380ms)
uv run toco-hw profile android           # Switch back to Android (0x4001)
uv run toco-hw wake && uv run toco-hw sleep
```

For the full UART binary protocol spec (COBS + CRC16-CCITT) and source module layout, see `firmware/README.md` in the repository root.

---

## 5. End-to-End Real-Device Bring-Up Pitfalls (11 Hard-Won Hardware Lessons)

Every item below was hit firsthand during ESP32-S3 + Pixel 8a bring-up and dual-OS expansion, and has been fixed cleanly in firmware or host code:

1. **`UART0` goes completely silent after disabling console logs**
   - Setting `CONFIG_ESP_CONSOLE_NONE=y` prevents text logs from corrupting the binary protocol, but also stops ESP-IDF from auto-mapping `UART_NUM_0` pins. You must explicitly call `uart_set_pin(UART_NUM_0, GPIO_NUM_43, GPIO_NUM_44, ...)` in `uart_transport.c`.
2. **macOS `pyserial` resets the ESP32 the instant it opens the CH343 serial port**
   - Toggling `dtr=False` / `rts=False` separately passes transiently through `(DTR=0, RTS=1)`, triggering the auto-download reset circuit and pulling `EN` low. Keep the defaults `DTR=True, RTS=True` when opening the port.
3. **Editing `sdkconfig.defaults` while the build keeps reusing a stale `sdkconfig`**
   - Dual-profile support requires `CONFIG_TINYUSB_HID_COUNT=3` and `CONFIG_TINYUSB_DEBUG_LEVEL=0` (otherwise `esp_rom_printf` leaks debug text onto UART0 and breaks COBS framing). If an existing `sdkconfig` is present, update it directly or delete it and run `reconfigure`. Also note that the ESP32-S3 only has 5 TX FIFOs (`EP0 + 4 IN`), so CDC must never be enabled on the OTG port.
4. **Broad Consumer descriptors cause Android/Linux to classify the device as `JOYSTICK | DPAD`**
   - Both in early BLE tests and on Android USB Interface 1, defining Consumer Control as a wide range `0x0000..0x03FF` includes `0x00E0 (Volume)`, which Linux/Android maps to `ABS_VOLUME` and tags as a gamepad. Replacing it with an explicit 8-bit discrete bitmap eliminates the misclassification completely.
5. **Including any `0x07` keyboard usage in the Android descriptor hides the soft keyboard**
   - Any `Usage Page 0x07` alphabetic key sets Android's `ALPHAKEY` flag and dismisses Gboard. The Android Profile must strip `0x07` entirely and keep Interface 1 at `SubClass=0, Protocol=0`.
6. **Array vs. Bitmap mix-up on `System Control 0x83` locks the screen instead of waking it**
   - TinyUSB's `TUD_HID_REPORT_DESC_SYSTEM_CONTROL` uses Array encoding (`1=Power, 2=Sleep, 3=Wake`), so wake MUST send **`0x03`**. Accidentally sending raw `0x83` as a bitmap sets bit 0 (`Power Down`) and turns a lit screen off.
7. **TinyUSB's `TUD_HID_REPORT_DESC_MOUSE()` is 5 bytes, not 4 bytes**
   - The macro appends a trailing 1-byte horizontal scroll (`AC Pan`) field. Always send all 5 bytes via `tud_hid_n_mouse_report()` (falling back to 3 bytes if the host switches to Boot Protocol).
8. **Linux `hid-multitouch` will not lift a finger on `Contact Count = 0`**
   - To make the kernel emit a clean `ABS_MT_TRACKING_ID = -1` release, you must send a frame with `count > 0` and the target slot's `Tip Switch = 0`, while keeping the entire report within the `54 B ≤ 64 B` single-packet limit.
9. **Android 17 edge navigation gestures fail on external mirrored displays**
   - When the external touchscreen binds to the external viewport, `EdgeBackGestureHandler` drops edge-back and bottom swipe-home gestures. The fix is to enable native **3-button navigation** on the phone, or invoke USB Consumer `BACK / HOME` directly via Interface 1.
10. **Uniform-velocity swipes trigger Android inertial fling overshoot**
    - Lifting off at constant swipe velocity leaves high residual speed, causing lists to fly past a dozen rows. Our default swipe uses a Minimum-Jerk braking `slow_drag` curve that decelerates to 0 velocity before lift-off—stopping dead with zero drift.
11. **PD charging + HDMI Always-On Display prevents USB Suspend, and wake-up needs ~1s for touch viewport activation**
    - On a powered hub with HDMI continuously driving AOD, a Pixel 8a kept idle for 5.5 minutes never suspends the USB bus (`usb_suspended=False`); verifying physical-layer `tud_remote_wakeup()` requires disconnecting power/HDMI for a direct bus test. Additionally, after waking from AOD, Android's `Touch Input Mapper` takes `~0.8–1.2s` to transition from `DISABLED` back to `DIRECT`—always allow viewport activation time before issuing the first touch after wake.
