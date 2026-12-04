@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
echo Devolviendo las facturas a la carpeta Inbox para repetir la demo...
echo.
.venv\Scripts\python setup_drive.py --reset
echo.
echo Listo. Ya puedes ejecutar 2-ejecutar-agente.bat
pause
