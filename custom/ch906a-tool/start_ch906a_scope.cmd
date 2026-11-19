@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem Default port COM21; override with CH906_PORT or --port.
if not defined CH906_PORT set "CH906_PORT=COM21"
set "PYTHONUTF8=1"

echo.
echo WARNING: this will hold %CH906_PORT% and listen on 6767/6768.
echo Type YES to start; anything else cancels.
set "CONFIRM="
set /p "CONFIRM=Type YES to start: "
if /I not "%CONFIRM%"=="YES" (
  echo Cancelled.
  exit /b 0
)

echo CH906A -> MotorScope TCL bridge
echo Port: %CH906_PORT%
echo Panel: http://127.0.0.1:6768/
python -m ch906a scope --motorscope auto %*
if errorlevel 1 pause
