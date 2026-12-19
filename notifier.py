from __future__ import annotations

import subprocess
import sys


def beep_alert(times: int = 3) -> None:
    if sys.platform != "win32":
        return
    try:
        import winsound
        import time

        for _ in range(times):
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            time.sleep(0.35)
    except Exception:
        pass


def send_windows_notification(title: str, message: str) -> None:
    """发送非阻塞的 Windows 桌面气球通知，不阻塞脚本自动检测滑块是否已完成。"""
    if sys.platform != "win32":
        return
    safe_title = title.replace("'", "''")
    safe_msg = message.replace("'", "''")
    ps_script = f"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$notify = New-Object System.Windows.Forms.NotifyIcon
$notify.Icon = [System.Drawing.SystemIcons]::Information
$notify.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Info
$notify.BalloonTipTitle = '{safe_title}'
$notify.BalloonTipText = '{safe_msg}'
$notify.Visible = $true
$notify.ShowBalloonTip(8000)
Start-Sleep -Seconds 9
$notify.Dispose()
"""
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass
