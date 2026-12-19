@echo off
rem Startet die Bambu-Testseite (Server + Browser).
rem Laeuft der Server schon, wird nur die Seite im Browser geoeffnet.
setlocal
rem Konsole auf UTF-8, damit Umlaute im Log richtig erscheinen
chcp 65001 >nul
cd /d "%~dp0"
set "PORT=8765"
set "URL=http://127.0.0.1:%PORT%"

rem --- Laeuft schon etwas auf dem Port?
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if %errorlevel%==0 (
    echo Der Server laeuft bereits. Oeffne %URL% ...
    start "" "%URL%"
    timeout /t 3 >nul
    exit /b 0
)

rem --- Voraussetzungen pruefen
if not exist ".venv\Scripts\python.exe" (
    echo FEHLER: Die Python-Umgebung fehlt: %cd%\.venv
    echo Einmalig anlegen mit:
    echo     python -m venv .venv
    echo     .venv\Scripts\python -m pip install paho-mqtt av numpy
    pause
    exit /b 1
)

echo Starte den Server auf %URL%
echo Dieses Fenster offen lassen. Beenden mit Strg+C oder durch Schliessen des Fensters.
echo Das Log steht in %cd%\logs\server.log
echo.
rem Browser oeffnen, sobald der Server antwortet (hoechstens 20 Sekunden warten)
start "" /min powershell -NoProfile -WindowStyle Hidden -Command "for ($i=0; $i -lt 40; $i++) { if (Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue) { Start-Process '%URL%'; break }; Start-Sleep -Milliseconds 500 }"

".venv\Scripts\python.exe" -u server.py
echo.
echo Der Server wurde beendet.
pause
