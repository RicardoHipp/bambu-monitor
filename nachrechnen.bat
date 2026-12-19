@echo off
rem Rechnet alle archivierten Drucke noch einmal durch und zeigt, wie genau die Zeitschaetzung war.
rem Der Bericht steht danach auch in archive\nachrechnen_bericht.txt
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo FEHLER: Die Python-Umgebung fehlt: %cd%\.venv
    pause
    exit /b 1
)
".venv\Scripts\python.exe" nachrechnen.py
echo.
pause
