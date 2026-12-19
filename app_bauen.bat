@echo off
rem Baut "Bambu Monitor" als eigenstaendiges Windows-Programm (ohne Python auf dem Zielrechner).
rem Ergebnis: dist\BambuMonitor\BambuMonitor.exe  und  dist\BambuMonitor.zip zum Weitergeben.
rem Voraussetzung: .venv mit  paho-mqtt av pyinstaller pywebview pystray pillow
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo FEHLER: Die Python-Umgebung fehlt: %cd%\.venv
    pause
    exit /b 1
)
if not exist build mkdir build
echo Zeichne das Programmsymbol ...
.venv\Scripts\python app.py --icon build\bambu.ico || goto :fehler
echo Verpacke das Programm, das dauert einige Minuten ...
.venv\Scripts\python -m PyInstaller --noconfirm --clean --windowed --name BambuMonitor ^
    --icon "%cd%\build\bambu.ico" --add-data "%cd%\web;web" ^
    --exclude-module shapely --exclude-module mapbox_earcut --exclude-module tkinter ^
    --distpath dist --workpath build\work --specpath build app.py || goto :fehler
copy /y LIESMICH.txt dist\BambuMonitor\ >nul || goto :fehler
echo Packe zum Weitergeben ...
.venv\Scripts\python -c "import shutil; shutil.make_archive('dist/BambuMonitor', 'zip', 'dist', 'BambuMonitor')" || goto :fehler
echo.
echo Fertig:  dist\BambuMonitor\BambuMonitor.exe
echo          dist\BambuMonitor.zip   (diese Datei weitergeben)
exit /b 0
:fehler
echo.
echo FEHLER beim Bauen, siehe Meldungen oben.
exit /b 1
