@echo off
setlocal
pushd "%~dp0" || exit /b 1
python main.py
set "app_exit_code=%errorlevel%"
popd
exit /b %app_exit_code%
