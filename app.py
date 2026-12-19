"""Bambu Monitor als Windows-App: eigenes Fenster, Symbol im Infobereich, kein Browser und keine Kommandozeile nötig.

Die App startet denselben Server wie server.py im Hintergrund und zeigt dessen Seite in einem eigenen Fenster
(Edge WebView2, bei Windows 10/11 vorhanden). Das Fenster zu schließen beendet das Programm nicht: Es läuft im
Infobereich weiter, damit Drucke weiter aufgezeichnet werden. Beendet wird über das Symbol im Infobereich.

Daten (Zugang, Lerngedächtnis, Protokoll, Archiv) liegen in %LOCALAPPDATA%\\BambuMonitor, siehe server.ROOT.

Start aus dem Quelltext zum Ausprobieren:   .venv\\Scripts\\python app.py
Als Programm verpacken:                      app_bauen.bat
"""
import ctypes, os, sys, threading, webbrowser

NAME = "Bambu Monitor"


def icon_image(size=64):
    """Programmsymbol: grünes Feld mit einer stilisierten Düse. Wird gezeichnet, damit keine Bilddatei nötig ist."""
    from PIL import Image, ImageDraw
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw, scale = ImageDraw.Draw(image), size / 64
    draw.rounded_rectangle([2*scale, 2*scale, 62*scale, 62*scale], radius=13*scale, fill=(0, 174, 66, 255))
    draw.rectangle([22*scale, 12*scale, 42*scale, 30*scale], fill=(20, 23, 26, 255))                       # Schaft
    draw.polygon([(18*scale, 30*scale), (46*scale, 30*scale), (35*scale, 46*scale), (29*scale, 46*scale)], fill=(20, 23, 26, 255))   # Kegel
    draw.rectangle([29*scale, 49*scale, 35*scale, 54*scale], fill=(255, 255, 255, 255))                    # Tropfen
    return image


def already_running():
    """Zweiten Start erkennen (benannter Windows-Mutex). Zwei Instanzen würden sich Drucker und Dateien teilen."""
    try:
        ctypes.windll.kernel32.CreateMutexW(None, False, "BambuMonitor-Instanz")
        return ctypes.windll.kernel32.GetLastError() == 183          # ERROR_ALREADY_EXISTS
    except (AttributeError, OSError):
        return False


def message(text):
    try:
        ctypes.windll.user32.MessageBoxW(None, text, NAME, 0x40)
    except (AttributeError, OSError):
        print(text)


def main():
    if already_running():
        message(f"{NAME} läuft schon. Das Symbol findest du im Infobereich unten rechts (eventuell hinter dem kleinen Pfeil).")
        return
    import server
    try:
        port = server.start(block=False)
    except SystemExit:
        message("Das Programm konnte keinen freien Port finden und wird beendet. Einzelheiten stehen im Protokoll.")
        return
    url = f"http://127.0.0.1:{port}/"
    try:
        import webview
    except Exception as error:                       # ohne WebView: Seite im Browser öffnen und im Vordergrund weiterlaufen
        server.log.warning("Eigenes Fenster nicht verfügbar (%s), öffne den Browser", type(error).__name__)
        webbrowser.open(url)
        threading.Event().wait()
        return

    webview.settings["ALLOW_DOWNLOADS"] = True      # sonst tun „Diagnosedatei“ und „Herunterladen“ (Zeitraffer) im Fenster nichts
    window = webview.create_window(NAME, url, width=1500, height=950, min_size=(900, 600), background_color="#14171a")
    state = {"quit": False, "icon": None}

    def show():
        window.show(); window.restore()

    def on_closing():
        # Schließen legt das Fenster nur in den Infobereich; die Aufzeichnung läuft weiter
        if state["quit"] or state["icon"] is None:
            return True
        window.hide()
        threading.Thread(target=tell_tray, daemon=True).start()
        return False

    def tell_tray():
        # Dem Benutzer sagen, wo das Programm geblieben ist: beim allerersten Schließen als Meldungsfenster (das kann
        # man nicht übersehen), danach jedes Mal als kurze Benachrichtigung am Symbol.
        marker = os.path.join(server.ROOT, "data", "tray_hinweis_gezeigt")
        text = ("Das Programm läuft im Infobereich weiter und zeichnet Drucke auf.\n\n"
                "Du findest das Symbol unten rechts neben der Uhr, eventuell hinter dem kleinen Pfeil ^.\n"
                "Doppelklick öffnet das Fenster wieder, Rechtsklick > Beenden schließt das Programm ganz.")
        try:
            if not os.path.exists(marker):
                os.makedirs(os.path.dirname(marker), exist_ok=True)
                open(marker, "w").close()
                message(text)
            elif state["icon"]:
                state["icon"].notify("Läuft im Infobereich weiter. Rechtsklick auf das Symbol > Beenden schließt das Programm ganz.", NAME)
        except Exception:
            pass

    def quit_app(*_):
        state["quit"] = True
        if state["icon"]:
            state["icon"].stop()
        window.destroy()

    window.events.closing += on_closing

    def make_diagnose():
        # Sammelt Protokoll und Druckerdaten (ohne Seriennummern und Zugangsdaten) in eine ZIP-Datei auf dem Desktop
        try:
            path = server.diagnose()
            message(f"Die Diagnosedatei liegt hier:\n{path}\n\nSeriennummern, Adressen und Zugangsdaten sind darin unkenntlich gemacht.")
            os.startfile(os.path.dirname(path))
        except Exception as error:
            message(f"Die Diagnosedatei konnte nicht erstellt werden ({type(error).__name__}).")

    def tray():
        try:
            import pystray
            menu = pystray.Menu(
                pystray.MenuItem("Öffnen", lambda *_: show(), default=True),
                pystray.MenuItem("Im Browser öffnen", lambda *_: webbrowser.open(url)),
                pystray.MenuItem("Datenordner öffnen", lambda *_: os.startfile(server.ROOT)),
                pystray.MenuItem("Diagnosedatei erstellen", lambda *_: threading.Thread(target=make_diagnose, daemon=True).start()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Beenden", quit_app))
            state["icon"] = pystray.Icon("BambuMonitor", icon_image(), NAME, menu)
            state["icon"].run()
        except Exception as error:                   # ohne Symbol im Infobereich beendet das Schließen des Fensters das Programm
            server.log.warning("Symbol im Infobereich nicht verfügbar (%s)", type(error).__name__)
            state["icon"] = None

    threading.Thread(target=tray, daemon=True).start()
    webview.start()
    if state["icon"]:
        state["icon"].stop()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--icon":        # für app_bauen.bat: Symboldatei schreiben
        icon_image(256).save(sys.argv[2], sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (256, 256)])
    else:
        main()
