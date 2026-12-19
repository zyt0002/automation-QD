@echo off
chcp 65001 >nul
cd /d E:\Code\qidian_auto
"E:\Code\qidian_auto\.venv\Scripts\python.exe" main.py run %*
echo.
pause
