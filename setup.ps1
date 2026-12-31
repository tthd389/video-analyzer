# Video Analyzer — cài đặt tự động cho Windows (PowerShell)
# Chạy:  powershell -ExecutionPolicy Bypass -File setup.ps1
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

function Step($msg) { Write-Host "`n=== $msg ===" -ForegroundColor Cyan }

Step 'Kiểm tra Python 3.10-3.12'
$py = $null
foreach ($c in 'python','py') {
  try {
    $v = & $c --version 2>&1
    if ($v -match 'Python 3\.(10|11|12)\.') { $py = $c; break }
  } catch {}
}
if (-not $py) {
  Write-Host 'Chưa thấy Python 3.10-3.12. Cài bằng winget...' -ForegroundColor Yellow
  winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
  $env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
  $py = 'python'
}
& $py --version

Step 'Kiểm tra ffmpeg/ffprobe'
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
  Write-Host 'Chưa có FFmpeg. Cài bằng winget...' -ForegroundColor Yellow
  winget install -e --id Gyan.FFmpeg --accept-source-agreements --accept-package-agreements
  $env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
}
ffmpeg -version | Select-Object -First 1

Step 'Tạo .venv + cài requirements.txt'
if (-not (Test-Path '.venv')) { & $py -m venv .venv }
& '.venv\Scripts\python.exe' -m pip install -U pip
& '.venv\Scripts\python.exe' -m pip install -r requirements.txt

Step 'Kiểm tra nguồn AI có sẵn (không cần điền key)'
& '.venv\Scripts\python.exe' -c "import analyze; c=analyze.resolve_ai_config(); print('AI:', ('tu do thay ' + str(c.get('base_url'))) if c.get('enabled') else c.get('reason'))"
Write-Host 'Nếu chưa thấy AI, copy .env.example thành .env và điền key (xem INSTALL_WITH_AI.md).' -ForegroundColor Yellow

Write-Host "`nOK! Chạy:  .venv\Scripts\python.exe web.py   rồi mở http://127.0.0.1:8765/" -ForegroundColor Green
