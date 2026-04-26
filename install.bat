@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo =============================
echo  CafeOS Server - Installer
echo =============================
echo.

rem --- 1. Check Python ---
where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python ne najden v PATH.
    echo Ustanovite Python 3.10+ s https://www.python.org/downloads/
    echo Pri ustanovke postavte galku "Add Python to PATH".
    pause
    exit /b 1
)
echo [OK] Python najden.
python --version
echo.

rem --- 2. Create venv if needed ---
if not exist ".venv\Scripts\python.exe" (
    echo [INFO] Sozdayu virtualnoe okruzhenie .venv...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Ne udalos sozdat venv.
        pause
        exit /b 1
    )
    echo [OK] .venv sozdano.
) else (
    echo [OK] .venv uzhe sushchestvuet.
)
echo.

rem --- 3. Install dependencies ---
echo [INFO] Obnovlyayu pip i ustanavlivayu zavisimosti...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Ne udalos ustanovit zavisimosti.
    pause
    exit /b 1
)
echo [OK] Zavisimosti ustanovleny.
echo.

rem --- 4. Generate SECRET_KEY into secret.env if not present ---
".venv\Scripts\python.exe" gen_secret.py
if errorlevel 1 (
    echo [ERROR] Ne udalos sozdat secret.env.
    pause
    exit /b 1
)
echo.

echo =============================
echo  Ustanovka zavershena!
echo =============================
echo.
echo Esli server budet dostupen s drugih komputerov,
echo otkroyte secret.env v bloknote i dobavte ih IP-adresa
echo v CAFEOS_CORS_ORIGINS cherez zapyatuyu, naprimer:
echo   CAFEOS_CORS_ORIGINS=http://localhost,http://127.0.0.1,http://192.168.1.10
echo.
echo Zatem zapustite start.bat dlya starta servera.
pause
