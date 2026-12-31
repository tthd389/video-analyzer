@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo.
echo === VIDEO ANALYZER (GIAO DIEN WEB) ===
echo Dang mo trinh duyet tai http://127.0.0.1:8765 ...
echo Giay server lai de tat.
echo.
python web.py %*
pause
