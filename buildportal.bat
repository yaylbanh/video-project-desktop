@echo off
setlocal
cd /d "%~dp0"

set "APP_NAME=VideoProjectManagerPortable"
set "DIST_DIR=%~dp0dist\%APP_NAME%"
set "BUILD_DIR=%~dp0build"
set "SPEC_FILE=%~dp0%APP_NAME%.spec"

echo ==========================================
echo BUILD PORTABLE - VIDEO PROJECT MANAGER
echo ==========================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [LOI] Khong tim thay Python trong PATH.
    pause
    exit /b 1
)

python -m PyInstaller --version >nul 2>nul
if errorlevel 1 (
    echo [INFO] Chua co PyInstaller, dang cai dat...
    python -m pip install pyinstaller
    if errorlevel 1 (
        echo [LOI] Cai PyInstaller that bai.
        pause
        exit /b 1
    )
)

echo [1/4] Xoa build cu...
if exist "%BUILD_DIR%" rmdir /s /q "%BUILD_DIR%"
if exist "%DIST_DIR%" rmdir /s /q "%DIST_DIR%"
if exist "%SPEC_FILE%" del /f /q "%SPEC_FILE%"

echo [2/4] Build app portable...
python -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --windowed ^
    --onedir ^
    --name "%APP_NAME%" ^
    --collect-all PIL ^
    main.py

if errorlevel 1 (
    echo.
    echo [LOI] Build that bai.
    pause
    exit /b 1
)

echo [3/4] Tao thu muc data va file chay nhanh...
if not exist "%DIST_DIR%\data" mkdir "%DIST_DIR%\data"
if exist "%~dp0data\settings.json" copy /y "%~dp0data\settings.json" "%DIST_DIR%\data\settings.json" >nul

> "%DIST_DIR%\Chay Video Project Manager.bat" echo @echo off
>> "%DIST_DIR%\Chay Video Project Manager.bat" echo cd /d "%%~dp0"
>> "%DIST_DIR%\Chay Video Project Manager.bat" echo start "" "%%~dp0%APP_NAME%.exe"

echo [4/4] Hoan tat.
echo.
echo Ban portable nam o:
echo %DIST_DIR%
echo.
echo File de bam chay:
echo %DIST_DIR%\Chay Video Project Manager.bat
echo.
pause
