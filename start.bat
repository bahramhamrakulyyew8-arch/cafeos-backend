@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo =============================
echo  CafeOS Server v4
echo =============================

rem --- 1. Check that install was run ---
if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv ne najden. Snachala zapustite install.bat
    pause
    exit /b 1
)
if not exist "secret.env" (
    echo [ERROR] secret.env ne najden. Snachala zapustite install.bat
    pause
    exit /b 1
)

rem --- 2. Load env vars from secret.env ---
for /f "usebackq eol=# tokens=1,* delims==" %%a in ("secret.env") do (
    if not "%%a"=="" set "%%a=%%b"
)

if "%SECRET_KEY%"=="" (
    echo [ERROR] SECRET_KEY pust v secret.env. Otredaktiruyte fail.
    pause
    exit /b 1
)

echo [OK] SECRET_KEY zagruzhen.
echo [OK] CAFEOS_CORS_ORIGINS=%CAFEOS_CORS_ORIGINS%
echo.

rem --- 3. Run server ---
".venv\Scripts\python.exe" -m uvicorn main:app --host 0.0.0.0 --port 8000
pause
