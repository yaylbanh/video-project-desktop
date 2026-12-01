@echo off
rem Tao file zip gui nguoi khac (khong kem du lieu ca nhan). Khong can tat app dang chay.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_share.ps1"
echo.
if errorlevel 1 (echo BUILD LOI - xem thong bao o tren.) else (explorer "%~dp0release\share")
pause
