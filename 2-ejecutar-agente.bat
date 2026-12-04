@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
echo Ejecutando el agente sobre la carpeta Inbox...
echo.
.venv\Scripts\python run_agent.py
echo.
echo Terminado. Revisa Coda, la carpeta Processed, Reports y tu correo.
pause
