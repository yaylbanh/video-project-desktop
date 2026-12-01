@echo off
rem Build va cap nhat ban dang dung trong dist\ (giu nguyen du lieu, tu sao luu ban cu vao backups\).
rem Phai TAT Video Project Manager truoc khi chay.
cd /d "%~dp0"
tasklist /FI "IMAGENAME eq VideoProjectManagerPortable.exe" | find /I "VideoProjectManagerPortable.exe" >nul
if not errorlevel 1 (
    echo Video Project Manager dang mo ^(hoac lich do tu dong dang chay^). Tat app roi chay lai file nay.
    pause
    exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_hongguo.ps1"
echo.
if errorlevel 1 (echo BUILD LOI - xem thong bao o tren.) else (echo Xong. Mo dist\VideoProjectManagerPortable\VideoProjectManagerPortable.exe)
pause
