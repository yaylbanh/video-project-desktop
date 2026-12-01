@echo off
rem Tao ban Sell rieng, khong ghi de ban dang dung va khong kem data ca nhan.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_sell.ps1" %*
if errorlevel 1 (
    echo BUILD LOI - xem thong bao o tren.
    exit /b 1
)
echo Video Project Manager da duoc tao trong release.
