param(
    [ValidateSet("install", "remove", "status")]
    [string]$Action = "install",
    [string]$Time = "09:30"
)

$TaskName = "QidianAutoDaily"
$PythonExe = "E:\Code\qidian_auto\.venv\Scripts\python.exe"
$ScriptArgs = "E:\Code\qidian_auto\main.py run"

if ($Action -eq "remove") {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Output "已移除定时任务: $TaskName"
    exit 0
}

if ($Action -eq "status") {
    Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | Format-List TaskName, State, Actions, Triggers
    exit 0
}

$trigger = New-ScheduledTaskTrigger -Daily -At $Time
$actionObj = New-ScheduledTaskAction -Execute $PythonExe -Argument $ScriptArgs -WorkingDirectory "E:\Code\qidian_auto"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName $TaskName -Trigger $trigger -Action $actionObj -Settings $settings -Description "每日自动执行起点读书双实例签到与章节卡任务" -Force | Out-Null
Write-Output "已注册每日定时任务 $TaskName（每天 $Time 自动运行）"
