@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo.
echo === VIDEO ANALYZER (CHAY BANG LINE) ===
echo Keo tha file video vao day hoac go duong dan, roi Enter.
echo.
set /p VIDEO="Duong dan video: "
set VIDEO=%VIDEO:"=%
if "%VIDEO%"=="" (
  echo Khong co duong dan. Thoat.
  pause
  exit /b 1
)
python analyze.py "%VIDEO%" %*
echo.
pause
