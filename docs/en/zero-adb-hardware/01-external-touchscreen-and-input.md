# Zero-ADB Hardware 01 · Full-Stack External Touchscreen & CJK Input Breakthrough

> **Language**: **English** | [简体中文](../../zh-CN/zero-adb-hardware/01-external-touchscreen-and-input.md)

> **Why push for a "Zero-ADB External Touchscreen"?**
> Most mobile automation stacks depend heavily on the ADB debugging channel (`adb shell input` / `screencap` / Accessibility Services). That breaks down whenever you need to run on devices where developer debugging is impractical, target cross-OS hardware, or escape the 1–2 second screenshot latency of wireless ADB.
>
> Starting from the hardware abstraction layer (`DeviceDriver` HAL), Toco interacts with a smartphone as a **standard external display + standard USB touchscreen**—zero ADB, zero root, and zero Accessibility permissions—while keeping all upper-layer orchestration and primitives 100% isomorphic with ADB mode.

Going truly zero-ADB takes far more than plugging in a cable. On real hardware, we had to solve **four tough engineering problems**: **low-latency video capture, three-space HDMI letterbox coordinate calibration, pure-touch CJK/Unicode text input, and idempotent screen wake-up from sleep**.

---

## 1. Physical Peripheral Topology & 50× Faster Frame Capture

The entire zero-ADB hardware pipeline consists solely of standard, plug-and-play consumer hardware:

```text
                         HDMI 1080p@60Hz (DP Alt-Mode)
  ┌───────────────────┐ ──────────────────────────────► ┌───────────────────────┐ ── USB 3.0 UVC ──► ┌───────────────┐
  │  Android Device   │                                 │ Standard UVC Capture  │                    │   Host Mac    │
  │ (Pixel 8a +       │                                 └───────────────────────┘                    │ (Toco Engine) │
  │  80% Bypass Pwr)  │ ◄── USB OTG (Std HID Touch) ─── ┌───────────────────────┐ ◄── UART 921600 ── │               │
  └───────────────────┘                                 │     ESP32-S3 MCU      │                    └───────────────┘
                                                        └───────────────────────┘
```

- **Physical bus isolation**: The ESP32-S3 exposes two physically separate interfaces—`UART/COM` connects to the Mac to receive high-rate micro-frame commands, while native `USB/OTG` plugs into the phone's USB-C hub and enumerates strictly as a pure USB HID touchscreen (avoiding extra serial ports or mass-storage interfaces that interfere with the phone's OS drivers).
- **30–50× faster frame capture**: Wireless ADB screenshots average `1,010–2,400 ms`. With a standard UVC capture card paired with a dedicated background capture thread (`UvcFrameGrabber`, which continuously refreshes an in-memory latest-frame slot to eliminate macOS camera buffer lag), single-frame reads measure just **`15.4 ms`**—with zero on-device screen-recording CPU overhead and no 180-second recording cap.
- **24/7 bypass charging**: The phone draws power through the hub with Android's 80% charge limit (Bypass Charging) enabled, preventing battery swelling and thermal throttling during prolonged stress tests.

---

## 2. Portrait HDMI Letterboxing & Android `TouchInputMapper` Three-Space Calibration

When a portrait phone (`1080 × 2400`, `9:20` aspect ratio) mirrors over HDMI onto a landscape `1920 × 1080` (`16:9`) canvas, the image scales centrally with black pillarboxes on the left and right:
- Vertically it spans the full `1080 px`; horizontally the active phone image width is `1080 × (1080 / 2400) = 486 px`, occupying `X ∈ [717, 1203]`. The UVC grabber thread automatically crops away the pillarboxes to emit a clean `486 × 1080` portrait frame.
- **Key AOSP behavior**: Per Android's `TouchInputMapper.cpp` (`findViewport`), when a phone is connected simultaneously to an external HDMI display and an external USB touchscreen, the OS binds the external touchscreen to `VIEWPORT_EXTERNAL`—i.e., the entire `1920 × 1080` output canvas!
- Consequently, with a logical HID range of `0..10800`, the phone's active content area maps to **`hid_x ∈ [4033.125, 6766.875]`** and **`hid_y ∈ [0, 10800]`**. Our `CalibrationProfile` unifies the linear mapping across all three spaces (`[0..1000]` normalized coordinates ↔ image pixels ↔ absolute HID coordinates). After 9-point calibration, physical tap landing error on the device is `< 2 px`.

---

## 3. Core Bottleneck Solved: Pure-Touch CJK/Unicode Input Without ADB (66 Clipboard Refresh Benchmarks)

Once ADB is removed, **text input—especially CJK characters, emoji, multiline text, and URLs—immediately becomes the single biggest blocker**. Why not simply plug in a physical or Bluetooth HID keyboard?
1. **USB/BLE HID Keyboard lacks UTF-8 support**: HID Keyboard (Usage Page `0x07`) can only transmit physical scancodes (ASCII and function keys), not Chinese characters or arbitrary Unicode.
2. **HID cannot populate the clipboard**: Even if you send `Ctrl+V`, the HID protocol has no mechanism to push a string into the phone's clipboard.
3. **Physical keyboards suppress the on-screen keyboard**: Android hides the soft keyboard by default whenever an alphabetic physical keyboard is attached, breaking all workflows that rely on on-screen IME UI.

### Solution: Lightweight LAN Clipboard Bridge + Pure-Touch Tap on the Keyboard Suggestion Chip
We built a minimal LAN clipboard bridge app on the phone (using standard `ClipboardManager.setPrimaryClip` on port `8765` with a Bearer Token—**zero Accessibility permissions and without replacing or hijacking the system IME**). After writing text to the clipboard, Toco simply taps the **clipboard suggestion chip** that automatically appears top-center on the system soft keyboard (such as Gboard) to commit the entire string in one touch!

One crucial engineering question determines whether this works reliably in production: **How fast does the soft keyboard's top suggestion chip actually refresh after a clipboard write, and do consecutive writes require dismissing and reopening the keyboard?**

### Zero-Clock-Skew Benchmark Methodology & 66-Write Dataset
To completely eliminate clock skew between the Mac and the phone, we wrote an independent observer app (separate package name from the bridge app) that renders a checksummed binary timestamp bar driven by the phone's own `SystemClock.elapsedRealtime` onto every screen frame. Capturing at `20 fps`, we decoded the phone timestamp from the exact same frame in which local OCR verified the `CLIP-...` token appearing in the keyboard region—completing **66 valid writes + 10 verbatim paste checks** (Pixel 8a · Android 17):

| Test Scenario | Detection Rate | Visible Latency p50 | p95 Latency | Observed Range | Key Engineering Takeaway |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **Top suggestion chip · rapid burst** (`n=20`) | 20/20 | **`111.0 ms`** | `167.3 ms` | `59–172 ms` | **19/20 refreshed before the next write; outstanding real-time speed!** |
| **Top suggestion chip · kept open** (`n=12`) | 12/12 | **`116.5 ms`** | `203.2 ms` | `77–267 ms` | **Refreshes dynamically without closing or reopening the keyboard!** |
| **Dismiss & reopen keyboard after write** (`n=6`) | 6/6 | `186.0 ms` | — | `183–212 ms` | Measures display latency after `showSoftInput` only |
| **Clipboard history panel · kept open** (`n=8`) | 8/8 | **`512.0 ms`** | `588.2 ms` | `352–599 ms` | 4.4× slower, and strings with URLs are auto-split into cards, dropping text |
| **Clipboard history panel · rapid burst** (`n=20`) | 20/20 | **`876.0 ms`** | `1,068.7 ms` | `449–1,101 ms` | Only 1/20 kept up; **never use for real-time paste confirmation** |

- **End-to-end latency breakdown**: LAN HTTP round-trip `~42–56 ms` → Android `setPrimaryClip` `~5–10 ms` → suggestion chip visual refresh `~111–117 ms` (worst case `267 ms`, so a `350 ms` wait budget in production guarantees 100% hit rate).
- **Verbatim integrity verification (`10/10 = 100%`)**: Across 5 test classes—plain English, Chinese, Emoji + diacritics (`emoji🙂 + café`), multiline text with newlines, and mixed URL + Chinese—tapping the top suggestion chip achieved **`5/5` exact character-for-character fidelity**.
- **Edge-case safeguard**: When writing to the clipboard on Android 17, the OS pops up a floating clipboard preview bubble on the far left (`nx < 180`). We explicitly constrain suggestion chip localization to the top-center keyboard band `nx ∈ [180, 820]`, eliminating accidental taps on the system overlay.

---

## 4. Pruning the MCP Tool Surface to Pure Touch (`33 → 24`) for 100% Hardware Isomorphism

Because a physical external touchscreen has no hardware keyboard, auditing our MCP tool surface exposed several legacy "pseudo-touch" shortcuts:
- `type_text` previously carried `clear_first=True` and `press_enter=True`, secretly injecting `Ctrl+A + DEL` or `KEYCODE_ENTER` under the hood. Not only did these fail on pure-touch hardware without a physical keyboard, they also failed silently on Flutter custom-drawn input fields even in ADB mode—giving the model a false promise that the field was cleared and causing consecutive search queries to concatenate!
- `press_key` mixed in keyboard-semantic keycodes.

Across four rounds of orthogonality cleanup, we pruned the tool table from **33 down to 24**, making ADB mode and pure-hardware touchscreen mode **100% semantically isomorphic**:
1. **Single-responsibility `type_text`**: Writes text to the clipboard and taps the soft keyboard suggestion chip—**completely removing `clear_first`, `press_enter`, and hidden shortcut parameters**.
2. **Native multi-tap `tap(..., count=1..20)`**: Locate once, tap N times—deleting 3 characters is simply `tap(⌫, count=3)`, which also allowed retiring the redundant `double_tap` tool.
3. **Explicit pure-touch clear and submit**: Clear fields via `tap(×)` first, or `long_press(Backspace, duration_ms=1200)` when no clear icon exists; submit searches explicitly by tapping the in-app Search button or the soft keyboard's bottom-right confirm key.
4. **Purified `press_key`**: Strictly limited to `BACK / HOME / RECENT / VOLUME_UP / VOLUME_DOWN`.

---

## 5. The Final Hurdle: Safe Screen Wake-Up from Sleep (`HID 0x83`)

A pure USB touchscreen has one inherent hardware limitation: **once the phone screen sleeps and locks, external touch events do not wake the display by default.**
Sending a standard power key (`KEYCODE_POWER` / `0x0030`) has toggle semantics—if the screen is already awake, triggering it turns the screen *off* and locks the phone. Sending an ordinary letter key risks typing into a focused input box or suppressing the soft keyboard.

The standard USB HID specification already defines an ideal idempotent solution: **`Generic Desktop (0x01) → System Control (0x80) → Usage 0x83 (System Wake Up)`** (mapped directly by the Linux kernel to `KEY_WAKEUP = 143` → Android `KEYCODE_WAKEUP`), paired with **`Remote Wakeup` (`bmAttributes = 0xA0`)** enabled in the USB configuration descriptor:
- **Single-cable, dual-layer USB wake (zero Bluetooth dependency)**: The ESP32 firmware mounts System/Media controls on Interface 1 of the Android Profile (with zero `0x07` keyboard collections, so it never suppresses the soft keyboard). If the USB bus has entered deep suspend, the firmware first signals physical-layer `tud_remote_wakeup()` to resume bus polling, then dispatches `0x83` (Array value `0x03`) to wake the display—while also supporting `0x02` for deterministic one-way sleep.
- **Strictly idempotent and safe**: On Pixel 8a (including after 5.5 minutes of idle sleep), single-cable USB dispatch takes `45 ms` and the capture card recovers a lit frame in `~475–530 ms`. Triggering wake 3 times in a row while the screen is already lit yields **`0.0` pixel difference** (never locks the screen, never injects stray characters into apps).
- **Ready for future iOS expansion**: The exact same firmware stores dual OS profiles in NVS (`ANDROID 0x4001` / `IOS 0x4002`); switching to iOS automatically enumerates a 3-interface standard Boot Keyboard + Mouse + Consumer Control device (`Left Ctrl` for idempotent wake, `0x019E` for one-way lock).

For full low-level details on the 200Hz ESP32-S3 external touchscreen firmware and real-device bring-up, continue to → **[Zero-ADB Hardware 02 · ESP32-S3 Dual-OS USB HID Firmware & Bring-Up Guide](02-esp32-s3-firmware-guide.md)**.
