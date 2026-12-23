# Complete Setup & AI-Assisted Installation Guide

> **Language**: **English** | [简体中文](../zh-CN/setup-guide.md)

> **Written for two readers**: Developers can follow this guide manually step by step, or **hand it directly to your AI coding assistant (Antigravity)** and let it walk through the "AI-Assisted Setup Checklist" at the end to verify your environment, flash firmware, and validate end-to-end execution.

---

## 1. Current Support Scope & Prerequisites

Before getting started, verify the currently tested support matrix to avoid hitting unadapted environment issues:

| Dimension | Currently Verified | Planned (Roadmap) |
| :--- | :--- | :--- |
| **Host AI Client** | **Antigravity** (full configuration including orchestrator agent, subagents, and skills) | Claude Code / Codex / other standard MCP clients |
| **Host OS** | **macOS (Apple Silicon)** (built-in zero-cost Apple Vision OCR) | Linux / Windows (switch to cross-platform backends such as RapidOCR) |
| **Phone Model & OS** | **Google Pixel series (verified on Pixel 8a / Android 17)** | Other Android brands and full iOS pipeline |
| **On-Screen Keyboard** | **Gboard** (relies on the top clipboard suggestion chip for pure-touch CJK/Unicode input) | Other third-party keyboards |
| **Device Connection Mode** | ① **Pure ADB Mode** (zero hardware, quick start)<br>② **Zero-ADB External Touchscreen Mode** (ESP32-S3 + UVC capture card) | — |

---

## 2. Common Phone Prerequisites (Required for Both Modes)

1. **Switch the keyboard to Gboard and enable the clipboard suggestion strip**:
   - Set **Gboard** as the system default input method.
   - Open `Gboard Settings → Clipboard` and enable **"Show recently copied text and images in suggestions bar"** (the core channel for one-tap pure-touch input of Chinese/Unicode text, emoji, and URLs).
2. **Switch system navigation to "3-button navigation"**:
   - Go to `Settings → System → Navigation mode` and select **3-button navigation** (Back / Home / Recents).
   - Why: When driving Android via an external physical touchscreen, the bottom three buttons are far more reliable than edge gestures, guaranteeing 100% consistent Back and Home triggers.
3. **Screen & lock screen settings (recommended)**:
   - For unattended long-horizon runs, **temporarily disable the lock screen PIN/password (set to "None" or "Swipe")** and extend the screen timeout (or keep the phone powered) so it does not lock mid-task.
   - In External Touchscreen Mode, the screen can be woken cleanly via standard `HID 0x83` (see [Zero-ADB Hardware 01](zero-adb-hardware/01-external-touchscreen-and-input.md)).
4. **Install and authorize the LAN Clipboard Bridge APK (for pure-touch text input)**:
   - Connect your phone and Mac to the same LAN Wi-Fi network.
   - Install the lightweight clipboard bridge APK provided in this repository (calls only standard `ClipboardManager.setPrimaryClip`; **requires no Accessibility permissions and does not replace the system IME**).
   - Launch it once to grant foreground keep-alive permission, then configure the phone's LAN IP, port (default `8765`), and custom Bearer Token in `.env.local`.

---

## 3. Choose Your Device Connection Mode

### Mode A: Pure ADB Mode (Zero Hardware Cost, 5-Minute Quick Start)

If you do not have external touchscreen hardware on hand, you can run Toco's full Python orchestration, OCR, and Decision Model stack over standard ADB (still **100% pure vision, zero XML accessibility tree**):
1. Enable **USB debugging** (or **Wireless debugging** on the same LAN) in your phone's Developer Options.
2. Connect the phone to your Mac via USB (or wirelessly with `adb pair` / `adb connect`), and run `adb devices` to confirm the status shows `device`.
3. Set the device driver to ADB mode in `.env.local`.

### Mode B: Zero-ADB External Touchscreen Mode (ESP32-S3 + HDMI UVC Capture Card)

Designed for the full hardware setup featuring **15ms low-latency frame capture** and **day-to-day operation with ADB completely turned off**:
- **Hardware BOM**: A phone supporting USB-C DisplayPort Alt Mode (Pixel 8a+) + USB-C multiport hub (PD power delivery + HDMI output + USB-A) + 1080p UVC HDMI capture card + ESP32-S3 dual-USB development board (CH343 UART + native USB OTG).
- **Physical Wiring Topology** (note that the two USB-C ports on the ESP32-S3 serve different roles—do not swap them):

```mermaid
flowchart LR
    Phone["Android Device (Pixel 8a)"] <-->|"USB-C Main Cable (Video + HID + Power)"| Hub["USB-C Hub (HDMI + USB-A + PD)"]
    PD["PD Charger"] -->|"Power"| Hub
    Hub -->|"HDMI 1080p@60Hz"| Cap["UVC HDMI Capture Card"]
    Cap -->|"USB 3.0 Video Stream (15ms)"| Mac["Host Mac (Toco Engine)"]
    Mac <-->|"USB-C #1: UART / COM Port"| ESP["ESP32-S3 Dual-USB Dev Board"]
    ESP -->|"USB-C #2: Native USB OTG (Pure HID Touchscreen)"| Hub
```

- **Smooth Initial Bring-Up Tip (Temporary Wireless ADB for First-Time Setup Only)**:
  - During initial flashing and calibration, wire the hardware as shown above and **temporarily enable Wireless ADB once**, allowing your AI assistant to complete the setup in a single pass:
    1. Build and flash the 200Hz ESP32-S3 external touchscreen firmware via ESP-IDF (`idf.py flash`) or standalone CLI (`uvx esptool`). See [ESP32-S3 Firmware & Bring-Up Guide](zero-adb-hardware/02-esp32-s3-firmware-guide.md) for pinouts, flash commands, and hardware pitfalls.
    2. Install the LAN Clipboard Bridge APK over ADB and automatically verify HTTP connectivity.
    3. Auto-calibrate the UVC capture card letterbox crop region and touchscreen coordinate mapping.
  - Once verification passes, **disable Wireless ADB and remove the debugging link**—all subsequent daily runs operate 100% over the physical USB HID touchscreen and live UVC video feed.

---

## 4. Host Dependencies, Local OCR & Decision Model API Key

### 1. Install Python Environment & Project Dependencies

```bash
# Requires Python 3.12+; uv is recommended
uv sync
cp .env.example .env.local
```

### 2. Local OCR Backends (Pluggable)

Toco decouples local text recognition behind an `OcrBackend` interface configurable in `.env.local`:
- **`vision` (default, zero extra downloads)**: Calls macOS's native Apple Vision framework (with `2× Bicubic` upscaling), using **0 MB resident memory** at `~220ms` per frame out of the box.
- **`rapidocr` / `hybrid` (optional high-accuracy mode)**: Tailored for dense small text and punctuation over lower-resolution UVC streams. On first activation, it automatically downloads `~20MB` of `PP-OCRv5_mobile` weights and runs in an isolated worker subprocess (**auto-exits after 60 seconds idle to reclaim RAM**).

### 3. Configure the Google Decision Model API Key (Free Tier Supported)

Toco's high-frequency visual decision engine defaults to a lightweight Google decision model (such as `gemini-decision-2`). You can obtain an API key directly from **[Google AI Studio](https://aistudio.google.com/)** and place it in `.env.local`:
- **Zero-cost personal onboarding**: Google AI Studio currently offers a generous **Free Tier** quota—more than enough for personal testing, debugging, and everyday task runs.

> [!CAUTION]
> **Critical Privacy & Security Notice (Must Read for Free Tier API Keys)**
>
> Under Google AI Studio's Free Tier terms of service, API request data may be used to evaluate and improve Google's models.
> - **When using a Free Tier key, NEVER operate the phone on any screen containing bank cards, passwords, government IDs, private chats, or confidential corporate information!**
> - For personal or production workflows involving sensitive data, always switch to a **Paid Tier API account** or **Google Cloud Vertex AI**, where data is not used for model training.

### 4. One-Command Health Check & Antigravity Integration

```bash
# End-to-end check: device link, capture stream, local OCR, clipboard bridge, and decision model
uv run toco doctor --probe-gemini
```

Once every check passes in green, register the repository's `.agents/plugins/toco` plugin (which includes the MCP server launcher, orchestrator/subagent definitions, and the `toco-android` skill) in **Antigravity**, restart to activate it, and begin controlling your phone with natural language.

*(Note: Full agent and skill orchestration prompts have currently been adapted and device-verified exclusively on **Antigravity**; templates for Claude Code, Codex, and other standard MCP clients are on the roadmap.)*

---

## 5. Automated Setup Checklist for Your AI Assistant (Antigravity)

If you are using Antigravity, simply pass this file to it and say: **"Please follow the AI-Assisted Setup Checklist in `docs/en/setup-guide.md` step by step to help me set up and verify my Toco environment."** The AI assistant should proceed strictly in the following order:

1. **Confirm Target Environment & Connection Mode**:
   - First ask the user: (1) whether they want **Pure ADB Quick Start** or **ESP32-S3 + UVC External Touchscreen Mode**; and (2) whether the phone is a Pixel running Gboard.
2. **Verify & Install Host Prerequisites**:
   - Check macOS version, `python3` (≥ 3.12), `uv`, and `adb`; run `uv sync` to install dependencies; if `.env.local` does not exist, copy `.env.example` and prompt the user to fill in their Decision Model API Key (**explicitly reiterate the Google AI Studio Free Tier privacy warning**).
3. **Walk Through Phone Prerequisites (Guide the User)**:
   - Confirm each item: Gboard is the default keyboard with the clipboard suggestion bar enabled, system navigation is set to 3-button mode, lock screen PIN is adjusted as needed, and phone and Mac share the same LAN.
4. **Mode-Specific Bring-Up**:
   - **Pure ADB Mode**: Guide USB or Wireless ADB pairing → verify with `adb devices` → install and authorize the LAN Clipboard Bridge APK.
   - **External Touchscreen Mode**: Guide physical wiring and temporary Wireless ADB → assist with building and flashing the ESP32-S3 firmware (refer to [ESP32-S3 Firmware & Bring-Up Guide](zero-adb-hardware/02-esp32-s3-firmware-guide.md)) → install and verify the LAN Clipboard Bridge APK → verify UVC video device index and letterbox crop → once all checks pass, remind the user they can disable Wireless ADB.
5. **Optional OCR Engine Prep**:
   - Confirm Apple Vision `2× Bicubic` works out of the box; if the user selects `rapidocr` or `hybrid`, trigger a smoke test to download `PP-OCRv5_mobile` weights and verify first-frame output.
6. **End-to-End Acceptance**:
   - Run `uv run toco doctor --probe-gemini` and confirm all checks are green.
   - Guide the user to verify that the `toco` plugin and MCP server are enabled in Antigravity, then execute a read-only `observe()` call to confirm end-to-end visual feedback works cleanly.
