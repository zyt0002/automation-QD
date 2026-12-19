# automation-QD

> **Disclaimer**: Personal study & experimental UI workflow automation toolkit for Android physical devices. **For personal learning and reference only.** No warranty is provided; do not use for any commercial or abusive purposes.

A lightweight, hybrid Android UI automation harness built with `uiautomator2`, `adbutils`, and local CPU-throttled ONNX OCR (`rapidocr-onnxruntime`). Designed to run deterministically across primary and dual-app (cloned) user spaces on physical Android devices over USB or wireless ADB.

## Architecture Highlights

- **Multi-Profile / Dual-App Orchestration (`phone_controller.py`)**:
  - Automatically discovers primary (`user 0`) and OEM dual-app user spaces (e.g., `user 999`) via `pm list users`.
  - Handles OEM resolver chooser dialogs (`DoubleAppResolverActivity`) to switch profiles cleanly without cross-session interference.
- **USB & Wireless ADB with LAN Auto-Discovery**:
  - Priority fallback chain: `USB -> saved LAN IP:port -> concurrent /24 subnet scan`.
  - Automatically updates `wifi_ip` in local `config.yaml` when the device receives a new DHCP lease.
- **Hybrid Hierarchy + Local OCR Engine (`qidian_bot.py`)**:
  - Uses Android Accessibility XML first; falls back to local `RapidOCR` automatically when WebView or custom canvas containers omit DOM nodes.
  - Pre-downscales screenshots to `540px` width and caps inference to 2 threads under Windows `BELOW_NORMAL` process priority to keep host CPU overhead minimal.
- **Human-in-the-Loop Verification Guard**:
  - Automatically pauses on interactive security challenges, triggers an audible alert and Windows desktop notification, and resumes once cleared manually. No verification bypass logic is included.

## Requirements

- Windows 10/11 (PowerShell)
- Python 3.12+ (recommended via `uv`)
- Physical Android device (Android 12+ tested) with **USB Debugging** and **USB Debugging (Security Settings / Simulated Input)** enabled

## Quick Setup

```powershell
# 1. Create virtual environment & install dependencies
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt

# 2. Create your local config (ignored by Git)
Copy-Item config.example.yaml config.yaml
# Edit config.yaml to match your local device model / profiles
```

## Usage

```powershell
# Check connected device (USB or Wireless) and detected user spaces
.\.venv\Scripts\python.exe main.py check

# One-click switch from USB to Wireless ADB (records IP into config.yaml)
.\.venv\Scripts\python.exe main.py wifi

# Run full workflow across enabled profiles
.\.venv\Scripts\python.exe main.py run

# Run a single user space only (e.g., 0 or 999)
.\.venv\Scripts\python.exe main.py run --user 999

# Dump current screen screenshot & XML hierarchy for debugging
.\.venv\Scripts\python.exe main.py inspect
```

### Convenience Scripts (Windows)
- `enable_wifi.bat`: Enables wireless ADB on the configured `wifi_port` and saves the device LAN IP.
- `run_qidian.bat`: Launches the full multi-profile workflow.
- `setup_schedule.ps1`: Registers or removes a daily Windows Scheduled Task.

## Privacy & Local Artifacts

`config.yaml`, `logs/`, `reports/`, and `.venv/` are excluded via `.gitignore` so personal identifiers, local IPs, and debug captures are never committed.
