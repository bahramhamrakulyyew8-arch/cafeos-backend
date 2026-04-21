@echo off
echo =============================
echo  CafeOS Server v4
echo =============================
cd /d "%~dp0"
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
pause
