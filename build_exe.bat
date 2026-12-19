@echo off
setlocal
cd /d "%~dp0"

echo ============================================================
echo KEVi - Alarm+ Bridge PyInstaller --onefile Build
echo ============================================================

python -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] PyInstaller is not installed. Run: pip install pyinstaller
    exit /b 1
)

echo.
echo [1/3] Building console EXE: dist\bridge_server.exe ...
python -m PyInstaller --clean --noconfirm bridge_server.spec
if errorlevel 1 (
    echo [ERROR] Failed to build bridge_server.exe
    exit /b 1
)

echo.
echo [2/3] Building background (--noconsole) EXE: dist\bridge_server_bg.exe ...
python -m PyInstaller --clean --noconfirm bridge_server_bg.spec
if errorlevel 1 (
    echo [ERROR] Failed to build bridge_server_bg.exe
    exit /b 1
)

echo.
echo [3/3] Building GUI config tool EXE: dist\config.exe ...
python -m PyInstaller --clean --noconfirm config.spec
if errorlevel 1 (
    echo [ERROR] Failed to build config.exe
    exit /b 1
)

echo.
echo ============================================================
echo Build succeeded! Output files:
dir /b "%~dp0dist\*.exe"
echo ============================================================
endlocal
exit /b 0
