"""G-Code eines Drucks vom Drucker holen (FTPS) und fuer die 3D-Ansicht aufbereiten.

parse_gcode() liefert je Schicht die Bahnen und - getrennt nach Ursache - die Zeitanteile, aus denen sich die
Dauer zusammensetzt. So kann der Server genau die Anteile nachregeln, die falsch eingeschaetzt waren.

Zwei Rechenverfahren, jeweils

    Zeit = Summe ueber Linienarten ( Faktor_Art * Grundzeit_Art )  +  w1 * Eckenanteil  +  w2 * Bahnanfaenge

  "a" Zuschlaege:  Grundzeit = Weg / Vorschub                      Eckenanteil = Zahl der Segmente
  "b" Simulation:  Grundzeit = Bewegungssimulation (vorsichtiges   Eckenanteil = Zeitunterschied zwischen
                   Eckentempo)                                     vorsichtigem und zuegigem Eckentempo
  Faktor_Art (Start 1.0) sagt, ob eine Linienart schneller oder langsamer laeuft als berechnet.
  w2 ist die Zeit je Bahnanfang (Rueckzug, Anfahren, Wiederansetzen).
Die Gewichte stehen als Liste  [Faktor je Linienart ..., w1, w2]  (Reihenfolge: TYPES, dann w1, w2).
Die Simulation liest Tempo (F), Beschleunigung (M204) und Achslimits (M201/M203) aus dem G-Code; wie der Drucker Ecken
und Kurven durchfaehrt, regelt _simulate mit dem Ruck aus M205 (siehe MACHINE).

Schicht:  {"z", "h": Schichthoehe, "Ta": [Grundzeit je Linienart, Verfahren a], "Tb": [dito, Verfahren b], "As", "Bd", "P",
           "paths", "pw": [Sollbreite je Bahn], "sw": [[tatsaechliche Breite je Segment] je Bahn], "vol": mm3,
           "zs": [[Hoehe je Punkt] je Bahn] nur, wenn die Hoehe innerhalb der Schicht steigt (Vasenmodus)}
Punkt:    [x, y, tA, segmente, tB, tBd, bahnanfaenge, linienart]   (Zeiten und Zaehler aufsummiert seit Schichtbeginn;
          linienart gilt fuer das Segment, das an diesem Punkt endet)
"""
import ftplib, io, json, math, os, re, socket, ssl, zipfile
import numpy as np

# Punkte, die der Browser bekommt. Bis MAX_POINTS wird nur ausgeduennt, was man von aussen nicht sieht (Innenwand,
# Fuellung); die Aussenwand bleibt fein (VISIBLE_TOLERANCE). Erst ueber MAX_POINTS_HARD wird auch sie groeber.
# Seit 21.12.2026 baut die Seite die Bahnkoerper als Instanzen auf der Grafikkarte (rund 72 Byte je Instanz statt
# 575 Byte je Punkt), seitdem gibt es dort keine feste Grenze mehr; die Zeichenzeit waechst aber mit der Punktzahl.
# Vorher 420 000 fuer alles, weil die Koerper-Ansicht nicht mehr als 450 000 Stuecke schaffte.
MAX_POINTS = 450_000
MAX_POINTS_HARD = 1_500_000
# Maschinenwerte der Bewegungsrechnung. Tempo und Beschleunigung jeder Bewegung stehen im G-Code (F-Wert je Zeile,
# M204 je Linienart, Achsgrenzen M201/M203). Wie der Drucker von einer Bewegung in die naechste faehrt, regelt eine
# einzige Regel fuer Ecken und Kurven (siehe _simulate):
#   Winkel: je schaerfer der Knick, desto langsamer; durch eine 90-Grad-Ecke geht es mit "ecke" mm/s
#   Kurve:  Tempo^2 <= quer * Beschleunigung der Linie * Radius (der Radius folgt aus Stuecklaenge und Winkel)
# Auch die Zahlen dieser Regel kommen aus der Druckdatei: die Beschleunigung zu 100 %, das Eckentempo ist der Ruck aus
# M205 (am H3C 9 mm/s). Nachgerechnet am 21.12.2026 an 23 Drucken (4245 Abschnitte), ohne jedes Lernen: mittlere
# Abweichung 0,70 s und in der Summe 1,1 % daneben; mit eigens angepassten Werten (98 %, 10,7 mm/s) waren es 0,68 s.
# Gemessen hatte die Regel der Kurventest vom 20.12.2026 (Aussenwand mit 7000 mm/s2: 110 mm/s bei Radius 2 mm,
# Lueckenfuellung mit 20000 mm/s2 fast doppelt so schnell); gegen die Rechnung davor (Ruck je Achse, 70 % der
# Beschleunigung) an fremden Teilen: Abschnitte ueber 3 s daneben 69 -> 17, in der ersten Schicht 13 -> 1.
#   beschleunigung   Anteil der Beschleunigung aus dem G-Code, den der Drucker laengs der Bahn faehrt
#   quer             Anteil, den er quer zur Bahn zulaesst (Kurven)
#   ecke             Tempo durch eine 90-Grad-Ecke als Vielfaches des Rucks aus M205, bei CORNER_REFERENCE mm/s2
#   ecke_mit_beschl  so stark waechst das Eckentempo (im Quadrat) mit der Beschleunigung der Linie: 0 = gar nicht
MACHINE = {"beschleunigung": 1.0, "quer": 1.0, "ecke": 1.0, "ecke_mit_beschl": 0.22}
CORNER_REFERENCE = 7000.0
# Zwei Werte lernt der Server je Drucker nach: Eckentempo und Beschleunigung. Dafuer wird jede Schicht zusaetzlich
# einmal mit MACHINE_STEP-fachem Eckentempo und einmal mit MACHINE_STEP-facher Beschleunigung (laengs und quer)
# gerechnet; der Unterschied ist je ein Anteil der Formel. Gewicht 0 = wie in der Druckdatei, 1 = um MACHINE_STEP
# zuegiger, dazwischen und darueber hinaus geradlinig.
MACHINE_STEP = 1.25
# Die beiden sind beim Lernen gekoppelt (siehe _fit). Eine Messung sagt meist nur "es dauert laenger als gerechnet",
# nicht ob das an den Ecken oder an der Beschleunigung liegt. Durften beide frei laufen, spielte das Lernen sie
# gegeneinander aus, bis einer am Anschlag hing (21.12.2026 nach zwei Drucken desselben Rings: Eckentempo 5,4 statt
# 10,7 mm/s, Beschleunigung 130 statt 98 %). Deshalb zwei Bremsen, jeweils so stark wie so viele Messungen:
#   COUPLING_KEEP_COMMON  wie weit beide zusammen von der Druckdatei wegduerfen
#   COUPLING_KEEP_APART   wie weit sie sich voneinander entfernen duerfen
# Nachgespielt an 24 Drucken mit dem Servercode: gleich genau wie frei (0,676 gegen 0,678 s mittlere Abweichung, je 14
# Abschnitte ueber 3 s), aber Eckentempo und Beschleunigung bleiben zwischen 90 und 110 % und hoechstens 6 Punkte
# auseinander; frei lagen sie zwischen 75 und 135 % und bis zu 51 Punkte auseinander.
COUPLING_KEEP_COMMON, COUPLING_KEEP_APART = 30.0, 300.0
# Tempostufen des Druckers. Die Stufe aendert zwei Dinge, und zwar verschieden stark: den Vorschub und die
# Beschleunigung. Die Prozentzahl, die der Drucker anzeigt und meldet (spd_mag), ist keins von beiden, sondern der
# Faktor, mit dem er seine Restzeit umrechnet - seine eigene Schaetzung, wie viel schneller der Druck im Ganzen wird.
# Quelle: X1Plus-Wiki "Speed Adjust UI", aus Protokollen der Firmware von X1, P1 und A1 gelesen (M220 K, M204.2 K,
# M73.2 R). Fuer H2/H3 nicht bestaetigt; am H3C spricht die einzige Messung auf Sport (19.12.2026, 14 min) weder klar
# dafuer noch dagegen. Die Werte sind deshalb Startwerte: Jede Stufe hat ihr eigenes Lernfach, und der Lernwert
# "Beschleunigung" zieht von hier aus nach.
# Bis 21.12.2026 wurden auf einer anderen Stufe alle Zeiten pauschal durch die angezeigte Prozentzahl geteilt. Das ist
# auf kurzen Bahnen und in Kurven falsch: Dort kommt der Drucker nicht auf Tempo, und es zaehlt die Beschleunigung.
#   anzeige         was der Drucker als Prozent meldet (durch 100)
#   vorschub        Faktor auf das Tempo jeder Bewegung
#   beschleunigung  Faktor auf die Beschleunigung jeder Bewegung
SPEED_LEVELS = {1: {"anzeige": 0.50, "vorschub": 0.7, "beschleunigung": 0.3},      # Leise
                2: {"anzeige": 1.00, "vorschub": 1.0, "beschleunigung": 1.0},      # Standard
                3: {"anzeige": 1.24, "vorschub": 1.4, "beschleunigung": 1.4},      # Sport
                4: {"anzeige": 1.66, "vorschub": 2.0, "beschleunigung": 1.6}}      # Ludicrous
# Fuer Anzeige und Hilfsprogramme, wenn keine Druckdatei geladen ist: Ruck des H3C und die Beschleunigungsanteile
CF_LO, CF_HI = 9.0, 9.0 * MACHINE_STEP                              # Eckentempo in mm/s: Grundrechnung, zuegig
ACC_LO, ACC_HI = MACHINE["beschleunigung"], MACHINE["beschleunigung"] * MACHINE_STEP   # Anteil der Beschleunigung: Grundrechnung, staerker

# Linienarten (Bambu schreibt sie als "; FEATURE: ..." in den G-Code), zu Gruppen zusammengefasst
TYPES = ["Außenwand", "Innenwand", "Füllung", "Massive Füllung", "Deckfläche", "Brücke", "Lückenfüllung",
         "Stützen", "Sonstiges", "Leerfahrten"]
T_OTHER, T_TRAVEL, T_BRIDGE, T_TOP = 8, 9, 5, 4
# Kurze Deckflaechen-Bahnen: Der Drucker verliert an jeder solchen Bahn eine feste Zeit (am H3C rund 16 ms), die die
# Simulation nicht kennt - wohl an der Wende zur naechsten Bahn. Bei Oberseiten aus sehr vielen kurzen Bahnen (z. B.
# schmale Stege, Luefterschaufeln) lief die Rechnung dadurch 10-20 % zu schnell. Deshalb wird ihre Anzahl je Schicht
# gezaehlt (layer["K"]) und die Zeit je Bahn mitgelernt. Nachgerechnet am 20.12.2026 an 1100 Schichten: Bei 4 und 8 mm
# Grenze gleich gut, bei 2 mm ohne Wirkung; andere Linienarten zeigen den Effekt nicht.
SHORT_TOP_MM = 4.0

# Vorlauf der Meldungen: Der Drucker liest den G-Code ein Stueck im Voraus ein und meldet eine Fortschrittsmarke oder
# einen Schichtwechsel schon beim Einlesen - die Duese ist dann noch eine feste Wegstrecke davor (am H3C rund 35 mm,
# gemessen am 20.12.2026 mit zwei Testdrucken und zwei normalen Drucken; eine feste Zahl Bewegungen passte nicht).
# Bei schnellem Druck sind das Zehntelsekunden, in langsamen Bruecken mehrere Sekunden. Der Parser legt deshalb zu jeder
# Marke und jedem Schichtende ab, wie lange die Duese fuer die letzten N mm davor braucht, fuer jede Strecke dieser
# Liste. Welche Strecke gilt, lernt der Server je Drucker aus den Marken (server.track_mark).
LEAD_CANDIDATES_MM = tuple(range(0, 85, 5))
LEAD_START_MM = 35
_FEATURE_TYPE = {"outer wall": 0, "overhang wall": 0, "floating vertical shell": 0, "inner wall": 1,
            "sparse infill": 2, "internal solid infill": 3, "bottom surface": 3, "top surface": 4, "ironing": 4,
            "bridge": 5, "internal bridge": 5, "gap infill": 6, "support": 7, "support interface": 7,
            "support transition": 7}
NT = len(TYPES)
# Zeitklassen: Jede Linienart wird nach dem Tempo aus dem G-Code in drei Klassen geteilt, und jede Klasse hat ihren
# eigenen gelernten Faktor. Derselbe Faktor fuer langsam und schnell gefahrene Bahnen einer Linienart passte nicht:
# Der Drucker verhaelt sich z. B. bei einer langsamen Deckflaeche anders als bei einer schnellen, und die Rechnung lag
# dann innerhalb der Schicht daneben, auch wenn die Summe stimmte. Nachgerechnet am 20.12.2026 an 17 Drucken, getestet
# jeweils an einem Teil, das nicht mitgelernt wurde: Abweichungen ueber 2 s an den Marken 160 -> 107, beim Turbofan CAP
# 54 -> 25. Eine zusaetzliche Teilung nach Segmentlaenge brachte darueber hinaus nichts (106).
# Leerfahrten zaehlen immer in ihre letzte Klasse ("schnell"); die Seite verlaesst sich darauf (letzter Faktor = Leerfahrt).
SPEED_LIMITS = (30.0, 120.0)                  # mm/s: bis hierher "langsam", bis hierher "mittel", darueber "schnell"
# Eine Bewegung mit genau 30 mm/s gehoert zu "langsam": Das Tempo wird aus Weg und Dauer zurueckgerechnet und liegt durch
# Rundung mal ein Haar darueber, mal darunter. Ohne diesen Spielraum fiel die Klasse an der Grenze zufaellig aus.
SPEED_EDGE = 1.0 + 1e-9
SPEED_NAMES = ("langsam", "mittel", "schnell")
SPEED_COUNT = len(SPEED_NAMES)
NK = NT * SPEED_COUNT                         # Zahl der Zeitklassen = Zahl der Faktoren fuer die Grundzeit
TIME_NAMES = [f"{type_name}, {speed_name}" for type_name in TYPES for speed_name in SPEED_NAMES]


def time_class(line_type, speed):
    """Nummer der Zeitklasse fuer eine Bahn der Linienart line_type, gefahren mit speed mm/s laut G-Code."""
    return line_type * SPEED_COUNT + (0 if speed <= SPEED_LIMITS[0] * SPEED_EDGE else 1 if speed <= SPEED_LIMITS[1] * SPEED_EDGE else 2)



# Feine Linienart je Bahnstueck, nur fuer die Ansicht "Linientyp" (Einfaerbung wie in Bambu Studio). Die Nummer ist die
# Stelle in dieser Liste; die Seite kennt dieselbe Reihenfolge (LINE_KINDS in web/index.html). Fuer die Zeitrechnung
# zaehlen weiter die groeberen TYPES.
LINE_KIND_FEATURES = ["inner wall", "outer wall", "overhang wall", "sparse infill", "internal solid infill", "top surface",
                      "bottom surface", "ironing", "bridge", "gap infill", "skirt", "brim", "support", "support interface",
                      "support transition", "prime tower", "custom"]
LINE_KIND_IRONING = LINE_KIND_FEATURES.index("ironing") if "ironing" in LINE_KIND_FEATURES else 7
LINE_KIND_CUSTOM = LINE_KIND_FEATURES.index("custom")
# Beim Ausduennen fuer den Browser geschont: die Linienarten, die man am Teil von aussen sieht, und wie fein (mm)
VISIBLE_LINE_KINDS = [LINE_KIND_FEATURES.index("outer wall"), LINE_KIND_FEATURES.index("overhang wall")]
VISIBLE_TOLERANCE = 0.008
_FEATURE_LINE_KIND = dict({name: number for number, name in enumerate(LINE_KIND_FEATURES)},
                          **{"floating vertical shell": 1, "internal bridge": 8})

# Startwerte der Gewichte je Verfahren: alle Linienarten 1.0, dann [w1, w2, w3]. Verfahren b: Eckenanteil 0 (also das
# Eckentempo aus MACHINE), 1 ms je Bahnanfang, Beschleunigungsanteil 0 (die Beschleunigung aus MACHINE). Bei
# Verfahren a ist der dritte Wert ohne Bedeutung (immer 0).
# Der letzte Wert ist die Zeit je kurzer Deckflaechen-Bahn in Sekunden (siehe SHORT_TOP_MM). Er startet bei 0: Ohne
# Messungen rechnet alles wie zuvor.
DEFAULTS = {"a": [1.0] * NT + [0.0034, 0.097, 0.0, 0.0], "b": [1.0] * NK + [0.0, 0.001, 0.0, 0.0]}
BOUNDS = {"a": [(0.6, 1.8)] * NT + [(0.0, 0.02), (0.0, 0.5), (0.0, 0.0), (0.0, 0.2)],
          "b": [(0.5, 2.2)] * NK + [(-2.0, 2.0), (0.0, 0.5), (-2.0, 2.0), (0.0, 0.2)]}


class ImplicitFTPS(ftplib.FTP_TLS):
    """FTPS mit implizitem TLS (Port 990) und Wiederverwendung der TLS-Sitzung auf dem Datenkanal."""

    def connect(self, host, port=990, timeout=20):
        self.host, self.port, self.timeout = host, port, timeout
        raw_socket = socket.create_connection((host, port), timeout)
        self.af = raw_socket.family
        self.sock = self.context.wrap_socket(raw_socket, server_hostname=host)
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    def ntransfercmd(self, cmd, rest=None):
        connection, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            connection = self.context.wrap_socket(connection, server_hostname=self.host, session=self.sock.session)
        return connection, size


# ---------------------------------------------------------------------------------------------------------------
# UNGETESTET (Anpassung 7 von 7 für andere Modelle, 19.12.2026): Druckdatei robuster holen. Nur nach dem Quelltext von
# Bambuddy (bambu_ftp.py, ftp_profiles.py, print_storage.py), BambuBoard (printerFiles.js) und ha-bambulab gebaut.
# Am H3C bleibt alles beim Alten, weil die bisherigen Wege zuerst versucht werden:
#   a) Verbindung: zuerst wie bisher; scheitert sie, noch einmal nur mit TLS 1.2 (X1C, H2D und P2S lehnen laut
#      Bambuddy TLS 1.3 ab).
#   b) Dateinamen: nach den bisherigen vier auch der Name mit Unterstrichen statt Leerzeichen, der Dateiname aus
#      "gcode_file" und der Ordner /model. P1 und A1 legen gesendete Dateien im Hauptordner ab, X1/H2 unter /cache.
# Nicht gelöst: Liegt die Datei im internen Speicher des Druckers (H2-Reihe, P2S ohne USB-Stick bzw. ohne
# "Gesendete Dateien auf externem Speicher"), ist sie über diesen Weg nicht erreichbar.
# ---------------------------------------------------------------------------------------------------------------
def _file_candidates(job_name, gcode_file=""):
    job_name = str(job_name or "")
    names = [f"/cache/{job_name}.gcode.3mf", f"/cache/{job_name}.3mf", f"/{job_name}.gcode.3mf", f"/{job_name}.3mf"]
    if job_name.lower().endswith(".3mf"):
        names = [f"/cache/{job_name}", f"/{job_name}"] + names
    extra = []                                   # ab hier neu
    bases = [job_name, job_name.replace(" ", "_")]
    gcode_name = str(gcode_file or "").rsplit("/", 1)[-1]
    if gcode_name and not gcode_name.lower().startswith("plate_"):       # "plate_1.gcode" ist nur der Name im Archiv, keine Datei
        for suffix in (".gcode.3mf", ".3mf", ".gcode"):
            if gcode_name.lower().endswith(suffix):
                gcode_name = gcode_name[:-len(suffix)]; break
        bases += [gcode_name, gcode_name.replace(" ", "_")]
    for base in bases:
        if not base:
            continue
        endings = [""] if base.lower().endswith(".3mf") else [".gcode.3mf", ".3mf"]
        for folder in ("/cache/", "/", "/model/"):
            extra += [folder + base + ending for ending in endings]
    return names + [name for name in dict.fromkeys(extra) if name not in names]


def _ftp_open(ip, code, tls12=False):
    tls_context = ssl.create_default_context(); tls_context.check_hostname = False; tls_context.verify_mode = ssl.CERT_NONE
    if tls12:
        tls_context.minimum_version = tls_context.maximum_version = ssl.TLSVersion.TLSv1_2
    ftp = ImplicitFTPS(context=tls_context)
    try:
        ftp.connect(ip, 990); ftp.login("bblp", code); ftp.prot_p()
    except Exception:
        try: ftp.close()
        except Exception: pass
        raise
    return ftp


def remote_stamp(ip, code, job_name):
    """Kennzeichen der Druckdatei auf dem Drucker (Name, Größe, Änderungszeit), ohne sie zu laden; None, wenn nicht
    feststellbar. Damit erkennt der Server, wenn der Drucker die Datei nach dem Laden noch ersetzt: Ein neuer Auftrag
    mit demselben Namen überschreibt die alte Datei erst während der Vorbereitung.
    Zuerst über den Dateidienst (dieselbe Datei, die fetch_gcode holt), sonst per FTP."""
    try:
        import dateidienst
        with dateidienst.FileService(ip, code, timeout=15) as service:
            newest = _newest_on_file_service(service, job_name)
        if newest:
            return (newest["path"], newest.get("size"), str(newest.get("time") or ""))
    except Exception:
        pass
    ftp = None
    try:
        try:
            ftp = _ftp_open(ip, code)
        except (OSError, EOFError, ftplib.Error):
            ftp = _ftp_open(ip, code, tls12=True)
        for path in _file_candidates(job_name):
            try:
                ftp.voidcmd("TYPE I")
                size = ftp.size(path)
            except ftplib.Error:
                continue
            try:
                modified = ftp.sendcmd("MDTM " + path)
            except ftplib.Error:
                modified = ""
            return (path, size, modified)
        return None
    except (OSError, EOFError, ftplib.Error):
        return None
    finally:
        try:
            if ftp: ftp.close()
        except Exception:
            pass


def _newest_on_file_service(service, job_name, gcode_file=""):
    """Juengste Datei im internen oder externen Speicher, die so heisst wie der Auftrag: {"path", "size", "time"} oder None."""
    wanted = {path.rsplit("/", 1)[-1].lower() for path in _file_candidates(job_name, gcode_file)}
    found = [entry for storage in ("emmc", None) for entry in service.list_files("model", storage)
             if str(entry.get("path", "")).rsplit("/", 1)[-1].lower() in wanted]
    return max(found, key=lambda entry: entry.get("time") or 0) if found else None


def _fetch_from_file_service(ip, code, job_name, gcode_file, progress=None):
    """Druckdatei ueber den Dateidienst des Druckers holen (Port 6000, siehe dateidienst.py) -> Bytes oder None.
    Der Dateidienst erreicht auch den internen Speicher. Dort legt der Drucker jede Druckdatei ab, ob ein USB-Stick
    steckt oder nicht (H3C, 21.12.2026: 22 s nach Auftragsbeginn vorhanden, ohne Stick, waehrend der Vorbereitung
    holbar). Wo die Datei liegt, meldet der Drucker nicht; deshalb werden interner und externer Speicher aufgelistet
    und die juengste Datei genommen, die so heisst wie der Auftrag. Die juengste, weil der Drucker eine aeltere Datei
    gleichen Namens ueberschreibt und auf dem Stick noch ein frueherer Stand liegen kann.
    Jeder Fehler ergibt None: Dann geht es wie bisher per FTP weiter (aeltere Modelle haben den Dienst nicht)."""
    try:
        import dateidienst
        with dateidienst.FileService(ip, code, timeout=60) as service:
            newest = _newest_on_file_service(service, job_name, gcode_file)
            if not newest:
                return None
            buffer = io.BytesIO()

            class Target:                        # reicht die geschriebenen Stuecke weiter und meldet den Fortschritt
                def write(self, piece):
                    buffer.write(piece)
                    if progress: progress(buffer.tell(), newest.get("size") or None)
            service.download(newest["path"], Target())
            return buffer.getvalue()
    except Exception:
        return None


def fetch_gcode(ip, code, job_name, gcode_file, progress=None):
    """Druckdatei vom Drucker laden und den G-Code der gedruckten Platte zurueckgeben (Text).
    Wirft RuntimeError mit einer verstaendlichen Meldung.
    progress: wird waehrend des Holens mit (Bytes bisher, Bytes gesamt oder None) aufgerufen.
    Zuerst ueber den Dateidienst (auch interner Speicher, kein USB-Stick noetig), sonst wie bisher per FTP vom Stick."""
    data, last_error = _fetch_from_file_service(ip, code, job_name, gcode_file, progress), None
    for tls12 in (False, True) if data is None else ():                  # zweiter Durchgang nur, wenn der erste an der Verbindung scheitert
        ftp = None
        try:
            ftp = _ftp_open(ip, code, tls12)
            for path in _file_candidates(job_name, gcode_file):
                buffer = io.BytesIO()
                try:
                    total_bytes = None
                    if progress:
                        try:
                            ftp.voidcmd("TYPE I"); total_bytes = ftp.size(path)
                        except (ftplib.Error, OSError, ValueError):
                            total_bytes = None

                    def received(block, buffer=buffer, total_bytes=total_bytes):
                        buffer.write(block)
                        if progress: progress(buffer.tell(), total_bytes)
                    ftp.retrbinary("RETR " + path, received)
                except ftplib.error_perm:
                    continue
                data = buffer.getvalue(); break
            last_error = None
            break                                # Verbindung hat geklappt: gefunden oder wirklich nicht da
        except (OSError, EOFError, ftplib.Error) as error:
            last_error = error
        finally:
            try:
                if ftp: ftp.close()
            except Exception:
                pass
    if last_error is not None:
        raise RuntimeError(f"Dateiabruf vom Drucker fehlgeschlagen ({type(last_error).__name__})") from None
    if data is None:
        raise RuntimeError("Druckdatei nicht auf dem Drucker gefunden (weder im internen Speicher noch auf dem USB-Stick)")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise RuntimeError("Druckdatei ist kein gueltiges 3mf-Archiv") from None
    wanted = "Metadata/" + (gcode_file or "").rsplit("/", 1)[-1]
    gcode_names = [name for name in archive.namelist() if name.lower().endswith(".gcode")]
    if not gcode_names:
        raise RuntimeError("Druckdatei enthaelt keinen G-Code")
    return archive.read(wanted if wanted in gcode_names else gcode_names[0]).decode("utf-8", "replace")


_GCODE_PARAMETER = re.compile(r"([XYZEFIJPSRT])(-?\d*\.?\d+)")
_DURATION_PART = re.compile(r"(\d+)\s*([dhms])")
STRIDE = 8


def _slicer_time(text, label="model printing time"):
    """Zeit aus der Kopfzeile des G-Codes in Sekunden: "model printing time" = reine Druckzeit ab der ersten Schicht,
    "total estimated time" = mit der Vorbereitung davor."""
    match = re.search(r";\s*" + label + r":\s*([^;\n]+)", text[:20000])
    if not match:
        return None
    seconds_per_unit = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(amount) * seconds_per_unit[unit] for amount, unit in _DURATION_PART.findall(match.group(1))) or None


def _bed_bounds(area):
    """Druckbett aus "printable_area" (Eckpunkte "0x0,330x0,330x320,0x320") als [x0, y0, x1, y1] oder None."""
    try:
        corners = [tuple(float(value) for value in corner_text.split("x")) for corner_text in area.split(",") if "x" in corner_text]
        xs, ys = [corner[0] for corner in corners], [corner[1] for corner in corners]
        return [min(xs), min(ys), max(xs), max(ys)] if len(corners) >= 3 and max(xs) > min(xs) and max(ys) > min(ys) else None
    except (ValueError, AttributeError):
        return None


def _conditions(text):
    """Druckbedingungen aus dem G-Code: Material der verwendeten Filamente, Duese, Schichthoehe, Profil."""
    def setting(key):
        match = re.search(r"^; %s = (.*)$" % key, text, re.M)
        return match.group(1).strip() if match else ""
    filament_types = [filament_type.strip() for filament_type in setting("filament_type").split(";") if filament_type.strip()]
    match = re.search(r"^; filament: ([\d,]+)", text[:20000], re.M)
    used_filaments = [int(number) for number in match.group(1).split(",")] if match else []
    materials = sorted({filament_types[number - 1] for number in used_filaments if 1 <= number <= len(filament_types)}) or sorted(set(filament_types[:1]))
    def head(key, default):
        match = re.search(r"^; %s\s*:\s*([\d.,]+)" % re.escape(key), text[:20000], re.M)
        values = [float(value) for value in match.group(1).split(",") if value] if match else []
        index = (used_filaments[0] - 1) if used_filaments else 0
        return values[index] if 0 <= index < len(values) else (values[0] if values else default)
    weight_match = re.search(r"^; total filament weight \[g\]\s*:\s*([\d.,]+)", text[:20000], re.M)
    return {"material": "+".join(materials) or "?", "nozzle": setting("nozzle_diameter").split(",")[0] or "?",
            "layer_height": setting("layer_height") or "?", "profile": setting("print_settings_id").strip('"') or "?",
            "filament_diameter": head("filament_diameter", 1.75), "density": head("filament_density", 1.24),
            "slicer_weight_g": sum(float(value) for value in weight_match.group(1).split(",") if value) if weight_match else None,
            # Farbe je Filament laut Slicer (Reihenfolge wie im Projekt, Filament 1 zuerst)
            "colours": [colour.strip() for colour in setting("filament_colour").split(";")] if setting("filament_colour") else [],
            "bed": _bed_bounds(setting("printable_area")),
            "printer_model": setting("printer_model").strip('"'),
            "bed_type": setting("curr_bed_type").strip('"'),
            # Name des Filaments je Nummer, z. B. "Bambu PLA Silk @BBL H3C": daraus die Oberfläche in der Ansicht "Realistisch"
            "filament_names": [name.strip().strip('"') for name in setting("filament_settings_id").split(";")] if setting("filament_settings_id") else []}         # im Slicer gewählte Druckplatte, z. B. "Textured PEI Plate"


def _simulate(moves, limits, machine):
    """Bewegungsrechnung einer Schicht. moves: Liste [dx, dy, dz, de, feed_mm_s, acc, stop_before] -> Liste der Dauern
    je Bewegung. machine: die Maschinenwerte (siehe MACHINE).

    Jede Bewegung faehrt mit dem Tempo und der Beschleunigung aus dem G-Code, begrenzt durch die Achsgrenzen. Am
    Uebergang zweier Bewegungen gilt eine einzige Regel fuer Ecken und Kurven:
      Winkel: v^2 <= ecke^2 * (Wurzel2 - 1) * s / (1 - s)   mit s = Sinus des halben Innenwinkels (gerade durch: frei)
      Kurve:  v^2 <= quer * a * Stuecklaenge / 2 * Tangens des halben Innenwinkels  (= quer * a * Radius), je Stueck
    Danach darf v^2 von Uebergang zu Uebergang hoechstens um 2 * a * Weg wachsen oder fallen (anfahren und bremsen).
    Gerechnet wird in Feldern statt in einer Schleife: eine Million Bewegungen brauchen etwa 0,2 s."""
    if len(moves) == 0:
        return []
    everything = np.asarray(moves, dtype=float)
    # Zeilen ohne Weg (etwa "G1 F6000", das nur den Vorschub setzt) sind keine Bewegung: Sie duerfen den Uebergang
    # zwischen ihren Nachbarn nicht unterbrechen. Ein Halt, der an ihnen haengt, gilt fuer die naechste echte Bewegung.
    real = (np.abs(everything[:, :4]) > 1e-9).any(axis=1)
    if not real.all():
        durations = np.zeros(len(everything))
        if real.any():
            stops_so_far = np.cumsum(everything[:, 6] != 0)
            positions = np.nonzero(real)[0]
            kept = everything[positions].copy()
            kept[:, 6] = np.diff(np.concatenate(([0], stops_so_far[positions]))) > 0
            durations[positions] = _simulate(kept, limits, machine)
        return durations.tolist()
    data = everything
    dx, dy, dz, de, feed, commanded = data[:, 0], data[:, 1], data[:, 2], data[:, 3], data[:, 4], data[:, 5]
    stop_before = data[:, 6] != 0
    k_along, k_cross = machine["beschleunigung"], machine["quer"]
    length = np.sqrt(dx * dx + dy * dy + dz * dz)
    only_extruder = length <= 1e-9
    length = np.where(only_extruder, np.abs(de), length)
    nothing = length <= 1e-9
    safe_length = np.maximum(length, 1e-12)
    components = [np.where(only_extruder, 0.0, dx), np.where(only_extruder, 0.0, dy), np.where(only_extruder, 0.0, dz), de]
    speed, accel = feed.copy(), commanded.copy()
    with np.errstate(divide="ignore", invalid="ignore"):
        shares = [np.abs(component) / safe_length for component in components]
        for axis in range(4):
            speed = np.minimum(speed, np.where(shares[axis] > 0, limits["v"][axis] / shares[axis], np.inf))
        for axis in range(4):
            accel = np.minimum(accel, np.where(shares[axis] > 0, limits["a"][axis] / shares[axis], np.inf))
    accel = np.where((de < 0) | only_extruder, np.minimum(accel, limits["a_retract"]), accel)
    in_plane = (dx != 0) | (dy != 0)
    accel = np.where(in_plane, accel * k_along, accel)
    accel = np.maximum(accel, 1e-6); speed = np.maximum(speed, 1e-9)
    speed_squared = speed * speed

    def shifted(values, first):
        result = np.empty_like(values); result[0] = first; result[1:] = values[:-1]
        return result
    unit = [component / safe_length for component in components[:3]]
    cos_inner = np.clip(-(unit[0] * shifted(unit[0], 0.0) + unit[1] * shifted(unit[1], 0.0) + unit[2] * shifted(unit[2], 0.0)), -1.0, 1.0)
    sin_half, cos_half = np.sqrt(0.5 * (1.0 - cos_inner)), np.sqrt(0.5 * (1.0 + cos_inner))
    previous_accel, previous_length = shifted(accel, accel[0]), shifted(length, 0.0)
    junction = np.minimum(speed_squared, shifted(speed_squared, 0.0))
    corner_squared = (machine["ecke"] * limits["j"][0]) ** 2 * (math.sqrt(2.0) - 1.0)        # Ruck aus M205 mal Faktor
    if machine["ecke_mit_beschl"]:
        corner_squared = corner_squared * (np.minimum(accel, previous_accel) / (CORNER_REFERENCE * k_along)) ** machine["ecke_mit_beschl"]
    with np.errstate(divide="ignore", invalid="ignore"):
        straight = sin_half >= 0.999999
        junction = np.minimum(junction, np.where(straight, np.inf, sin_half / (1.0 - sin_half) * corner_squared))
        cross = 0.5 * k_cross / k_along * sin_half / cos_half
        junction = np.minimum(junction, np.where(straight, np.inf, cross * length * accel))
        junction = np.minimum(junction, np.where(straight, np.inf, cross * previous_length * previous_accel))
    # kein Durchfahren: am Schichtanfang, nach einem Halt, vor und nach reinen Extruder-Bewegungen, bei Umkehr
    halt = stop_before | only_extruder | shifted(only_extruder, True) | (cos_inner > 0.999999) | nothing | shifted(nothing, True)
    halt[0] = True
    junction = np.where(halt, 0.0, junction)
    gain = np.where(nothing, 0.0, 2.0 * accel * length)
    before = np.concatenate(([0.0], np.cumsum(gain)))                 # Summe von 2*a*Weg vor jeder Bewegung
    entry = np.minimum.accumulate((junction + before[:-1])[::-1])[::-1] - before[:-1]       # bremsen koennen
    entry = np.minimum(entry, before[-1] - before[:-1])                                     # am Schichtende steht die Duese
    entry = np.maximum(np.minimum.accumulate(entry - before[:-1]) + before[:-1], 0.0)       # anfahren koennen
    exit_squared = np.empty_like(entry); exit_squared[:-1] = entry[1:]; exit_squared[-1] = 0.0
    speed_in, speed_out = np.sqrt(np.minimum(entry, speed_squared)), np.sqrt(np.minimum(exit_squared, speed_squared))
    with np.errstate(divide="ignore", invalid="ignore"):
        accel_distance = (speed_squared - speed_in * speed_in) / (2 * accel)
        decel_distance = (speed_squared - speed_out * speed_out) / (2 * accel)
        peak = np.sqrt(np.maximum((2 * accel * length + speed_in * speed_in + speed_out * speed_out) / 2, 0.0))
        too_short = accel_distance + decel_distance > length
        durations = np.where(too_short, (2 * peak - speed_in - speed_out) / accel,
                             (2 * speed - speed_in - speed_out) / accel + (length - accel_distance - decel_distance) / speed)
    return np.where(nothing, 0.0, np.nan_to_num(durations, nan=0.0, posinf=0.0)).tolist()


def _rounded_path(path):
    """Die Werte einer Bahn auf das runden, was die Seite braucht: x, y und die Zeiten auf 2 Stellen, der Eckenanteil
    auf 3. Die Zaehler (Segmente, Bahnanfaenge, Zeitklasse) bleiben ganze Zahlen. Lange Bahnen in einem Zug als Feld."""
    if len(path) < 40 * STRIDE:
        return [value if position in (3, 6, 7) else round(value, 3 if position == 5 else 2)
                for index, value in enumerate(path) for position in (index % STRIDE,)]
    table = np.asarray(path, dtype=float).reshape(-1, STRIDE)
    table[:, [0, 1, 2, 4]] = np.round(table[:, [0, 1, 2, 4]], 2); table[:, 5] = np.round(table[:, 5], 3)
    rounded = table.ravel().tolist()
    for position in (3, 6, 7):
        rounded[position::STRIDE] = path[position::STRIDE]
    return rounded


class _PointTable:
    """Alle Bahnpunkte einer Druckdatei als ein Feld, zum Ausduennen fuer den Browser. Ein Punkt faellt weg, wenn er von
    der Verbindung seiner beiden Nachbarn hoechstens `tolerance` abweicht, zwischen ihnen liegt (kein Umkehrpunkt) und
    die Segmente davor und danach dieselbe Zeitklasse, dieselbe feine Linienart und praktisch dieselbe Breite haben.
    Anfang und Ende jeder Bahn bleiben. In einem Durchgang faellt von zwei benachbarten Punkten nie beides weg; die
    Durchgaenge wiederholen sich, bis kaum noch etwas wegfaellt. (Bis 20.12.2026 lief das Punkt fuer Punkt in einer
    Schleife und brauchte bei grossen Dateien ein Drittel der ganzen Ladezeit.)"""

    def __init__(self, layers):
        from itertools import chain
        paths = [path for layer in layers for path in layer["paths"]]
        self.table = np.fromiter(chain.from_iterable(paths), dtype=float).reshape(-1, STRIDE)
        counts = np.fromiter((len(path) // STRIDE for path in paths), dtype=np.int64, count=len(paths))
        self.path_of = np.repeat(np.arange(len(paths)), counts)
        starts = np.concatenate(([0], np.cumsum(counts)[:-1]))
        # Breite und feine Linienart des Segments, das an einem Punkt endet (am ersten Punkt einer Bahn: keins)
        self.width = np.full(len(self.table), np.nan); self.kind = np.full(len(self.table), -1, dtype=np.int64)
        segment_rows = np.ones(len(self.table), dtype=bool); segment_rows[starts] = False
        self.width[segment_rows] = np.fromiter(chain.from_iterable(widths for layer in layers for widths in layer["sw"]), dtype=float)
        # Hoehe je Punkt, wo eine Schicht sie mitbringt (layer["zs"], Vasenmodus); sonst unbenutzt
        self.height = np.zeros(len(self.table))
        if any("zs" in layer for layer in layers):
            self.height = np.fromiter(chain.from_iterable(heights for layer in layers
                                                          for heights in (layer["zs"] if "zs" in layer else ([0.0] * (len(path) // STRIDE) for path in layer["paths"]))), dtype=float)
        self.kind[segment_rows] = np.fromiter(chain.from_iterable(kinds for layer in layers for kinds in layer["sk"]), dtype=np.int64)

    def thin(self, tolerance, visible_tolerance=None):
        # Was man am Teil von aussen sieht (Aussenwand, Ueberhang-Wand), weicht hoechstens VISIBLE_TOLERANCE ab, egal wie
        # stark der Rest ausgeduennt werden muss. (Bis 21.12.2026 galt fuer alles dieselbe, schrittweise verdoppelte Grenze;
        # beim Teelichthalter fiel so auch an der Aussenwand die Haelfte der Punkte weg, ihre Rundungen wurden zu Vielecken,
        # die in jeder Schicht anders lagen - die Wand sah wellig aus, obwohl der G-Code von Lage zu Lage auf 0,02 mm sauber war.)
        for _ in range(12):
            table, path_of = self.table, self.path_of
            count = len(table)
            if count < 3:
                break
            x, y = table[:, 0], table[:, 1]
            inner = np.zeros(count, dtype=bool)
            inner[1:-1] = (path_of[1:-1] == path_of[:-2]) & (path_of[1:-1] == path_of[2:])
            dx, dy = x[2:] - x[:-2], y[2:] - y[:-2]
            mid_x, mid_y = x[1:-1] - x[:-2], y[1:-1] - y[:-2]
            chord = np.hypot(dx, dy)
            with np.errstate(divide="ignore", invalid="ignore"):
                deviation = np.where(chord > 1e-9, np.abs(mid_x * dy - mid_y * dx) / chord, np.hypot(mid_x, mid_y))
            between = (mid_x * dx + mid_y * dy >= 0) & ((x[2:] - x[1:-1]) * dx + (y[2:] - y[1:-1]) * dy >= 0)
            same = (table[1:-1, 7] == table[2:, 7]) & (self.kind[1:-1] == self.kind[2:]) & (np.abs(self.width[1:-1] - self.width[2:]) <= 0.03)
            allowed = np.where(np.isin(self.kind[1:-1], VISIBLE_LINE_KINDS), min(tolerance, visible_tolerance or VISIBLE_TOLERANCE), tolerance)
            candidate = inner.copy(); candidate[1:-1] &= (deviation <= allowed) & between & same
            # von jeder Folge benachbarter Kandidaten nur jeden zweiten nehmen
            position = np.arange(count)
            run_start = np.maximum.accumulate(np.where(candidate & ~np.concatenate(([False], candidate[:-1])), position, 0))
            remove = candidate & ((position - run_start) % 2 == 0)
            removed = int(remove.sum())
            if not removed:
                break
            keep = ~remove
            self.table, self.path_of, self.width, self.kind, self.height = table[keep], path_of[keep], self.width[keep], self.kind[keep], self.height[keep]
            if removed < 0.01 * count:
                break
        return len(self.table)

    def write_back(self, layers):
        counts = np.bincount(self.path_of, minlength=int(self.path_of[-1]) + 1 if len(self.path_of) else 0)
        ends = (np.cumsum(counts) * STRIDE).tolist()
        flat = self.table.ravel().tolist()
        for position in (3, 6, 7):
            flat[position::STRIDE] = self.table[:, position].astype(np.int64).tolist()
        widths, kinds, heights = self.width.tolist(), self.kind.tolist(), self.height.tolist()
        path_number, start = 0, 0
        for layer in layers:
            new_paths, new_widths, new_kinds, new_heights = [], [], [], []
            for _ in layer["paths"]:
                end = ends[path_number]; path_number += 1
                new_paths.append(flat[start:end])
                new_widths.append(widths[start // STRIDE + 1:end // STRIDE]); new_kinds.append(kinds[start // STRIDE + 1:end // STRIDE])
                new_heights.append(heights[start // STRIDE:end // STRIDE])
                start = end
            layer["paths"], layer["sw"], layer["sk"] = new_paths, new_widths, new_kinds
            if "zs" in layer: layer["zs"] = new_heights


def _lead_seconds(tail, lengths, seconds, index):
    """Wie lange braucht die Duese fuer die letzten N mm Weg vor der Bewegung <index>? Eine Zahl je Strecke aus
    LEAD_CANDIDATES_MM. tail: Bewegungen vor dieser Schicht als (Laenge, Sekunden), die juengste zuletzt."""
    result, wanted = [], 0
    covered_mm = covered_seconds = 0.0
    position, in_tail = index - 1, False
    while wanted < len(LEAD_CANDIDATES_MM):
        target = LEAD_CANDIDATES_MM[wanted]
        if covered_mm >= target:
            result.append(round(covered_seconds, 3)); wanted += 1; continue
        if position < 0 and not in_tail:
            position, in_tail = len(tail) - 1, True
        if position < 0:                      # kein Weg mehr davor bekannt: was da ist, gilt fuer alle laengeren Strecken
            result.append(round(covered_seconds, 3)); wanted += 1; continue
        move_mm, move_seconds = tail[position] if in_tail else (lengths[position], seconds[position])
        position -= 1
        if covered_mm + move_mm >= target and move_mm > 0:      # die Strecke endet mitten in dieser Bewegung
            result.append(round(covered_seconds + move_seconds * (target - covered_mm) / move_mm, 3)); wanted += 1
            # dieselbe Bewegung kann auch laengere Strecken abdecken: ohne sie zu verbrauchen noch einmal pruefen
            while wanted < len(LEAD_CANDIDATES_MM) and covered_mm + move_mm >= LEAD_CANDIDATES_MM[wanted]:
                result.append(round(covered_seconds + move_seconds * (LEAD_CANDIDATES_MM[wanted] - covered_mm) / move_mm, 3)); wanted += 1
        covered_mm += move_mm; covered_seconds += move_seconds
    return result


def parse_gcode(text, skip=(), with_marks=False, progress=None, feed_factor=1.0, accel_factor=1.0):
    """skip: Kennnummern von Bauteilen, die am Drucker abgewaehlt wurden ("Objekt ueberspringen"). Der Drucker
    uebergeht dann alles zwischen "M624 <Maske>" und "M625" dieses Bauteils, auch die Anfahrt; der Slicer schreibt
    die Kennnummer als Kommentar davor ("; start printing object, unique label id: N").

    with_marks: zusaetzlich je Schicht die Fortschrittsmarken des Slicers ablegen ("M73 P<Prozent> R<Restminuten>").
    Der Drucker meldet Prozent und Restminuten in dem Moment, in dem er an der Marke vorbeikommt - das sind
    Messpunkte innerhalb der Schicht. layer["marks"] = [[Prozent, Restminuten, Anteile bis zu dieser Stelle, Vorlauf], ...],
    die Anteile in derselben Reihenfolge wie features(layer, "b"). Der Server richtet daran die Animation aus.

    feed_factor, accel_factor: Vorschub und Beschleunigung jeder Bewegung mal diesem Faktor (Tempostufe des Druckers,
    siehe SPEED_LEVELS). Die Achsgrenzen bleiben, und die Tempo-Klasse einer Bahn richtet sich weiter nach dem Tempo in
    der Datei: Eine Bahn wechselt durch die Stufe nicht ihre Klasse.

    progress: wird beim Einlesen aufgerufen, fuer die Ladeanzeige: ("einlesen", Schichten fertig, Schichten gesamt,
    Bewegungen bisher) nach jeder Schicht und ("ausduennen", None, None, Bewegungen) vor dem Ausduennen."""
    skip = set(skip); skipping = False
    x = y = z = 0.0
    feed = 1800.0              # mm/min
    acceleration = 10000.0
    limits = {"v": [500.0, 500.0, 20.0, 30.0], "a": [20000.0, 20000.0, 500.0, 5000.0],
           "j": [9.0, 9.0, 1.0, 2.5], "a_retract": 5000.0}
    absolute_xyz, absolute_e, last_e = True, False, 0.0
    layers = []
    current_layer = None                 # aktuelle Schicht
    # Bewegungen der aktuellen Schicht, spaltenweise: je Bewegung nur, was sich staendig aendert (Endpunkt, Hoehe danach,
    # gefoerderte Menge, Tempo). Was lange gleich bleibt (Beschleunigung, Linienart, Breite, Filament, Schichthoehe),
    # steht als Ereignis "ab Bewegung n gilt Wert v" daneben und wird am Schichtende auf die Bewegungen verteilt.
    # (Bis 20.12.2026 entstanden je Bewegung zwei Tupel mit zusammen 21 Werten; das Lesen war damit der langsamste Teil.)
    end_x, end_y, end_z, extruded_e, move_speed = [], [], [], [], []
    arc_dz = {}                    # Bewegung -> Hoehenschritt, wo er nicht einfach die Differenz der Hoehen ist (Stuecke eines Kreisbogens)
    waits, stops = {}, []          # Bewegung -> Wartezeit davor; Bewegungen, vor denen die Duese steht
    layer_start = [0.0, 0.0, 0.0]  # Position zu Beginn der Schicht
    accel_events, type_events, kind_events, width_events, tool_events, height_events = [], [], [], [], [], []
    line_type = T_OTHER            # Linienart der gerade gedruckten Bahnen
    line_kind = LINE_KIND_CUSTOM   # feine Linienart (LINE_KIND_FEATURES), nur fuer die Ansicht "Linientyp"
    tool = 0                   # aktives Filament (Nummer im Slicer, ab 0): der G-Code wechselt es mit "T<n>"
    line_width = 0.45              # Linienbreite laut G-Code ("; LINE_WIDTH:"), fuer die Koerper-Ansicht
    pending_height = None           # Schichthoehe laut G-Code ("; LAYER_HEIGHT:")
    line_layer_height = None        # Schichthoehe, die fuer die gerade gelesenen Bahnen gilt
    in_layer_change_header = False  # zwischen "; CHANGE_LAYER" und der Hoehenangabe im Kopf des Schichtwechsels
    pending_z = None
    pending_wait = 0.0; pending_stop = False
    layers_by_m73 = "\nM73 L" in text  # Schichtwechsel dort, wo ihn auch der Drucker meldet
    expected_layers = text.count("\nM73 L") if layers_by_m73 else text.count("\n; CHANGE_LAYER")     # nur fuer die Ladeanzeige
    moves_read = 0
    mark_positions = []             # Fortschrittsmarken der aktuellen Schicht: (Anzahl Bewegungen davor, Prozent, Restminuten)
    previous_tail = []              # die letzten Bewegungen der vorigen Schicht als (Laenge, Sekunden), fuer den Vorlauf
    conditions = _conditions(text)
    feed_per_second = feed_factor / 60.0                 # Vorschub im G-Code (mm/min) -> mm/s auf dieser Tempostufe
    spiral_mode = re.search(r"^; spiral_mode = 1\s*$", text, re.M) is not None       # Vasenmodus laut Slicer
    filament_area = math.pi * (conditions["filament_diameter"] / 2) ** 2   # Querschnitt des Filaments, mm2
    xmin = ymin = 1e9; xmax = ymax = -1e9

    def reset_columns():
        """Ablage fuer die naechste Schicht leeren; was gerade gilt, steht als erstes Ereignis wieder drin."""
        for column in (end_x, end_y, end_z, extruded_e, move_speed, stops):
            column.clear()
        arc_dz.clear(); waits.clear()
        layer_start[:] = (x, y, z)
        for events, value in ((accel_events, acceleration), (type_events, line_type), (kind_events, line_kind), (width_events, line_width),
                              (tool_events, tool), (height_events, line_layer_height)):
            events.clear(); events.append((0, value))

    def spread(events, count, dtype):
        """Ereignisse "ab Bewegung n gilt Wert v" auf count Bewegungen verteilen (das juengste Ereignis gilt)."""
        positions = np.fromiter((event[0] for event in events), dtype=np.int64, count=len(events))
        values = np.array([np.nan if event[1] is None else event[1] for event in events], dtype=dtype)
        return values[np.searchsorted(positions, np.arange(count), side="right") - 1]

    def finish_layer():
        nonlocal mark_positions, previous_tail, moves_read, xmin, xmax, ymin, ymax
        record_count = len(end_x)
        moves_read += record_count
        if current_layer is None:
            reset_columns(); mark_positions, previous_tail = [], []; return
        if record_count:
            x1, y1, height_after = np.array(end_x), np.array(end_y), np.array(end_z)
            extruded, speed = np.array(extruded_e), np.array(move_speed)
            x0, y0 = np.concatenate(([layer_start[0]], x1[:-1])), np.concatenate(([layer_start[1]], y1[:-1]))
            height_step = height_after - np.concatenate(([layer_start[2]], height_after[:-1]))
            if arc_dz:
                height_step[np.fromiter(arc_dz.keys(), dtype=np.int64, count=len(arc_dz))] = np.fromiter(arc_dz.values(), dtype=float, count=len(arc_dz))
            wait = np.zeros(record_count); stop_before = np.zeros(record_count)
            if waits:
                wait[np.fromiter(waits.keys(), dtype=np.int64, count=len(waits))] = np.fromiter(waits.values(), dtype=float, count=len(waits))
            if stops:
                stop_before[stops] = 1.0
            step_x, step_y = x1 - x0, y1 - y0
            segment_length = np.hypot(step_x, step_y)
            with np.errstate(divide="ignore", invalid="ignore"):
                # Dauer nach Vorschub: Weg in der Ebene; ohne solchen Weg die Hoehe, sonst die gefoerderte Menge
                feed_duration = np.where(segment_length > 0, segment_length, np.where(height_step != 0, np.abs(height_step), np.abs(extruded))) / speed
            draw = (extruded > 0) & (segment_length > 0)
            segment_type, segment_kind = spread(type_events, record_count, np.int64), spread(kind_events, record_count, np.int64)
            line_widths, filaments = spread(width_events, record_count, float), spread(tool_events, record_count, np.int64)
            bead_height = spread(height_events, record_count, float)          # ohne Angabe: nan
            move_table = np.column_stack([step_x, step_y, height_step, extruded, speed, spread(accel_events, record_count, float) * accel_factor, stop_before])
            if draw.any():
                xmin, xmax = min(xmin, float(x0[draw].min()), float(x1[draw].min())), max(xmax, float(x0[draw].max()), float(x1[draw].max()))
                ymin, ymax = min(ymin, float(y0[draw].min()), float(y1[draw].min())), max(ymax, float(y0[draw].max()), float(y1[draw].max()))
        else:
            x0 = y0 = x1 = y1 = feed_duration = wait = line_widths = extruded = bead_height = height_after = segment_length = np.zeros(0)
            draw = np.zeros(0, dtype=bool); segment_type = filaments = segment_kind = np.zeros(0, dtype=np.int64)
            move_table = np.zeros((0, 7))
        # Grundrechnung, dazu einmal mit zuegigerem Eckentempo und einmal mit staerkerer Beschleunigung (beides negativ:
        # so viel kuerzer waere es). Die Unterschiede sind die Anteile, an denen der Server diese zwei Werte nachlernt.
        cautious = np.asarray(_simulate(move_table, limits, MACHINE), dtype=float)
        brisk = np.asarray(_simulate(move_table, limits, dict(MACHINE, ecke=MACHINE["ecke"] * MACHINE_STEP)), dtype=float)
        full_acceleration = np.asarray(_simulate(move_table, limits, dict(MACHINE, beschleunigung=MACHINE["beschleunigung"] * MACHINE_STEP, quer=MACHINE["quer"] * MACHINE_STEP)), dtype=float)
        current_layer["Ba"] = round(float(full_acceleration.sum() - cautious.sum()), 3)
        # Ab hier wird die ganze Schicht spaltenweise gerechnet statt Bewegung fuer Bewegung (seit 20.12.2026; die
        # Schleife davor brauchte bei grossen Dateien rund ein Drittel der Ladezeit).
        TRAVEL_CLASS = T_TRAVEL * SPEED_COUNT + SPEED_COUNT - 1
        layer_height = current_layer.get("h") or 0.2
        with np.errstate(divide="ignore", invalid="ignore"):
            nominal_speed = np.where(feed_duration > 0, segment_length / feed_duration, 0.0) / feed_factor      # Tempo laut Datei
        speed_class = np.where(nominal_speed <= SPEED_LIMITS[0] * SPEED_EDGE, 0, np.where(nominal_speed <= SPEED_LIMITS[1] * SPEED_EDGE, 1, 2))
        record_class = np.where(draw, segment_type * SPEED_COUNT + speed_class, TRAVEL_CLASS)       # Zeitklasse je Bewegung
        corner_step = brisk - cautious
        # aufsummiert bis einschliesslich jeder Bewegung; die Wartezeit steht vor ihrer Bewegung und zaehlt als Leerfahrt
        feed_time_after, cautious_time_after = np.cumsum(wait + feed_duration), np.cumsum(wait + cautious)
        corner_delta_after = np.cumsum(corner_step)
        draw_records = np.flatnonzero(draw); segment_count = len(draw_records)
        # Bahn = Folge von Druckbewegungen ohne Leerfahrt dazwischen
        if segment_count:
            starts_run = np.ones(segment_count, dtype=bool); starts_run[1:] = draw_records[1:] != draw_records[:-1] + 1
            run_first = np.flatnonzero(starts_run)                           # erste Druckbewegung jeder Bahn (Nummer unter den Druckbewegungen)
            run_of_segment = np.cumsum(starts_run) - 1
            path_count = len(run_first)
            run_length = np.diff(np.append(run_first, segment_count))
            first_record, last_record = draw_records[run_first], draw_records[np.append(run_first[1:] - 1, segment_count - 1)]
        else:
            run_first = run_of_segment = run_length = first_record = last_record = np.zeros(0, dtype=np.int64); path_count = 0
        # Tatsaechliche Breite jedes Segments aus der gefoerderten Filamentmenge (E-Wert): darin stecken Flussrate,
        # Zuschlaege je Bahnart und variable Breiten. Bahn = Rechteck mit runden Kanten; Bruecken liegen als freier
        # runder Faden. Glaetten meldet eine eigene, winzige Hoehe (z. B. 0,0228 mm). Die Bahn liegt aber auf der
        # fertigen Oberflaeche: Sie zaehlt mit der Hoehe der Bahnen davor und bestimmt die Schichthoehe nicht mit.
        drawn_kind, drawn_type, drawn_length = segment_kind[draw_records], segment_type[draw_records], segment_length[draw_records]
        drawn_height = bead_height[draw_records]
        ironing = drawn_kind == LINE_KIND_IRONING
        if ironing.any():
            last_bead = np.maximum.accumulate(np.where(~ironing, np.arange(segment_count), -1))
            drawn_height = np.where(ironing, np.where(last_bead >= 0, drawn_height[np.maximum(last_bead, 0)], np.nan), drawn_height)
        has_height = ~np.isnan(drawn_height) & (drawn_height != 0)
        counts_for_height = has_height & (drawn_type != T_BRIDGE) & ~ironing
        effective_height = np.where(has_height, drawn_height, layer_height)
        with np.errstate(divide="ignore", invalid="ignore"):
            cross_section = extruded[draw_records] * filament_area / drawn_length
            segment_width = np.where(drawn_type == T_BRIDGE, np.sqrt(4 * cross_section / math.pi), cross_section / effective_height + effective_height * 0.2146)
        segment_width = np.round(np.clip(segment_width, 0.05, 3.0), 3)
        volume = float(extruded[draw_records].sum() * filament_area)
        # kurze Deckflaechen-Bahn: die Linienart mit der meisten Zeit ist Deckflaeche, und die Bahn ist kuerzer als SHORT_TOP_MM
        short_top = np.zeros(path_count, dtype=np.int64)
        if path_count:
            time_by_type = np.bincount(run_of_segment * NT + drawn_type, weights=cautious[draw_records], minlength=path_count * NT).reshape(path_count, NT)
            path_length = np.bincount(run_of_segment, weights=drawn_length, minlength=path_count)
            short_top = ((time_by_type.argmax(axis=1) == T_TOP) & (path_length < SHORT_TOP_MM)).astype(np.int64)
        short_top_so_far = np.cumsum(short_top)
        short_top_count = int(short_top_so_far[-1]) if path_count else 0
        if path_count:
            # Z-Hub: Vor laengeren Leerfahrten hebt der Drucker die Duese an (bzw. senkt das Bett) und setzt am Ziel
            # wieder ab. Die Animation zeigt das (layer["pz"]: Hubhoehe in mm bei der Anfahrt dieser Bahn, 0 ohne Hub).
            # Hoechste Stelle der Leerfahrten zwischen dem Ende der vorigen Bahn und dem Anfang dieser.
            travel_height = np.where(draw, -np.inf, height_after); travel_height[last_record[-1] + 1:] = -np.inf
            highest_before = np.maximum.reduceat(travel_height, np.append(0, last_record[:-1] + 1))
            hop = np.where(np.isinf(highest_before), 0.0, highest_before - height_after[first_record])
            path_hops = np.where((hop >= 0.05) & (hop <= 5.0), np.round(hop, 2), 0.0).tolist()
            # Punkte: je Bahn der Anfangspunkt, dann das Ende jedes Segments
            point_table = np.empty((segment_count + path_count, STRIDE))
            start_rows, end_rows = run_first + np.arange(path_count), np.arange(segment_count) + run_of_segment + 1
            point_table[end_rows] = np.column_stack([x1[draw_records], y1[draw_records], feed_time_after[draw_records], np.arange(1, segment_count + 1),
                                                    cautious_time_after[draw_records], corner_delta_after[draw_records], run_of_segment + 1, record_class[draw_records]])
            point_table[start_rows] = np.column_stack([x0[first_record], y0[first_record], feed_time_after[first_record] - feed_duration[first_record], run_first,
                                                      cautious_time_after[first_record] - cautious[first_record], corner_delta_after[first_record] - corner_step[first_record],
                                                      np.arange(1, path_count + 1), record_class[first_record]])
            point_table[:, [0, 1, 2, 4]] = np.round(point_table[:, [0, 1, 2, 4]], 2); point_table[:, 5] = np.round(point_table[:, 5], 3)
            flat = point_table.ravel().tolist()
            for position in (3, 6, 7):                                       # Zaehler und Zeitklasse bleiben ganze Zahlen
                flat[position::STRIDE] = point_table[:, position].astype(np.int64).tolist()
            point_ends = (np.cumsum(run_length + 1) * STRIDE).tolist(); segment_ends = np.cumsum(run_length).tolist()
            width_list, kind_list = segment_width.tolist(), drawn_kind.tolist()
            # Hoehe je Bahnpunkt im Vasenmodus: Die Duese steigt dort auf jeder Runde stetig um eine Schichthoehe. Nur wenn
            # der Slicer die Datei so ausweist (spiral_mode = 1) - auch andere Dateien haben kleine Hoehenunterschiede in
            # einer Schicht, etwa schraeg angesetzte Naehte; die bleiben wie bisher auf der Hoehe der Schicht.
            point_height = np.empty(segment_count + path_count)
            point_height[end_rows] = height_after[draw_records]
            point_height[start_rows] = np.concatenate(([layer_start[2]], height_after[:-1]))[first_record]
            height_list = np.round(point_height, 3).tolist() if spiral_mode and float(point_height.max() - point_height.min()) > 0.02 else None
            if height_list is not None: current_layer["zs"] = []
            point_start = segment_start = 0
            for point_end, segment_end in zip(point_ends, segment_ends):
                current_layer["paths"].append(flat[point_start:point_end])
                current_layer["sw"].append(width_list[segment_start:segment_end]); current_layer["sk"].append(kind_list[segment_start:segment_end])
                if height_list is not None: current_layer["zs"].append(height_list[point_start // STRIDE:point_end // STRIDE])
                point_start, segment_start = point_end, segment_end
            current_layer["pw"].extend(line_widths[first_record].tolist()); current_layer["pf"].extend(filaments[first_record].tolist())
            current_layer["pk"].extend(short_top_so_far.tolist()); current_layer["pz"].extend(path_hops)

        def shares_before(position):
            """Anteile bis vor die Bewegung <position> (wie features(layer, "b")): Zeit je Zeitklasse, Eckenanteil,
            Bahnanfaenge, Beschleunigungsanteil, kurze Deckflaechen-Bahnen."""
            position = min(position, record_count)
            class_times = np.bincount(record_class[:position], weights=cautious[:position], minlength=NK)
            class_times[TRAVEL_CLASS] += wait[:position].sum()
            corner_delta = float(corner_delta_after[position - 1]) if position else 0.0
            # eine Bahn zaehlt als kurze Deckflaechen-Bahn, sobald die Leerfahrt nach ihr gelesen ist (oder die Schicht endet)
            closed = int(np.searchsorted(last_record, position - 1, side="left")) if position < record_count else path_count
            return [round(value, 3) for value in class_times.tolist()] + [round(corner_delta, 4), int(np.searchsorted(first_record, position, side="left")),
                    round(float((full_acceleration[:position] - cautious[:position]).sum()), 4), int(short_top_so_far[closed - 1]) if closed else 0]
        marks = [[percent, remaining_minutes, shares_before(moves_before)] for moves_before, percent, remaining_minutes in mark_positions]
        if with_marks:
            # Vorlauf: Sekunden fuer die letzten N mm vor jeder Marke und vor dem Ende der Schicht (siehe LEAD_CANDIDATES_MM)
            move_lengths, move_seconds = segment_length.tolist(), (cautious + wait).tolist()
            for mark, (moves_before, _, _) in zip(marks, mark_positions):
                mark.append(_lead_seconds(previous_tail, move_lengths, move_seconds, min(moves_before, record_count)))
            current_layer["Le"] = _lead_seconds(previous_tail, move_lengths, move_seconds, record_count)
            new_tail, tail_mm = [], 0.0
            for move in reversed(list(zip(move_lengths, move_seconds))):
                new_tail.append(move); tail_mm += move[0]
                if tail_mm >= LEAD_CANDIDATES_MM[-1]: break
            previous_tail = (previous_tail + new_tail[::-1]) if tail_mm < LEAD_CANDIDATES_MM[-1] else new_tail[::-1]
            current_layer["marks"] = marks
        if counts_for_height.any():      # z. B. 0,2 statt der 0,1 aus dem Schichtkopf, wenn in dieser Schicht nur das 0,2-mm-Teil druckt
            heights, first_seen, group = np.unique(drawn_height[counts_for_height], return_index=True, return_inverse=True)
            length_by_height = np.bincount(group, weights=drawn_length[counts_for_height])
            # die Hoehe mit der meisten Bahnlaenge; bei Gleichstand die zuerst gedruckte
            best = max(range(len(heights)), key=lambda index: (length_by_height[index], -first_seen[index]))
            current_layer["h"] = float(heights[best])
        current_layer["vol"] = round(volume, 2)                 # gefoerdertes Volumen dieser Schicht, mm3
        type_times_feed = np.bincount(np.where(draw, segment_type, T_TRAVEL), weights=feed_duration, minlength=NT)
        type_times_feed[T_TRAVEL] += wait.sum() + pending_wait
        type_times_sim = np.bincount(record_class, weights=cautious, minlength=NK)
        type_times_sim[TRAVEL_CLASS] += wait.sum() + pending_wait
        current_layer.update(Ta=[round(value, 2) for value in type_times_feed.tolist()], Tb=[round(value, 2) for value in type_times_sim.tolist()],
                             As=segment_count, Bd=round(float(corner_delta_after[-1]) if record_count else 0.0, 3), P=path_count, K=short_top_count)
        reset_columns(); mark_positions = []

    def new_layer():
        nonlocal current_layer, pending_z, pending_height, pending_wait, pending_stop
        finish_layer()
        if progress: progress("einlesen", len(layers), expected_layers, moves_read)
        current_layer = {"z": pending_z, "h": pending_height, "Ta": [0.0] * NT, "Tb": [0.0] * NK, "As": 0, "Bd": 0.0, "P": 0,
               "paths": [], "pw": [], "sw": [], "pf": [], "sk": [], "pk": [], "pz": []}   # pw: Sollbreite je Bahn, sw: Breite je Segment, pf: Filament je Bahn, sk: feine Linienart je Segment, pk: kurze Deckflaechen-Bahnen bis einschliesslich dieser Bahn, pz: Z-Hub bei der Anfahrt
        layers.append(current_layer)
        pending_z = None; pending_height = None; pending_wait = 0.0; pending_stop = True

    for line in text.splitlines():
        if not line:
            continue
        first_char = line[0]
        if first_char == ";":
            if line.startswith("; FEATURE:"):
                line_type = _FEATURE_TYPE.get(line[10:].strip().lower(), T_OTHER)
                line_kind = _FEATURE_LINE_KIND.get(line[10:].strip().lower(), LINE_KIND_CUSTOM)
                type_events.append((len(end_x), line_type)); kind_events.append((len(end_x), line_kind))
            elif line.startswith("; LINE_WIDTH:"):
                try:
                    line_width = float(line.split(":", 1)[1].replace(",", ".")) or line_width      # der Reinigungsturm schreibt "0,800000"
                    width_events.append((len(end_x), line_width))
                except ValueError:
                    pass
            elif line.startswith("; LAYER_HEIGHT:"):
                try:
                    height_value = float(line.split(":", 1)[1].replace(",", "."))
                except ValueError:
                    continue
                # Die Angabe steht einmal im Kopf jedes Schichtwechsels und noch einmal mitten in der Schicht, wenn dort
                # ein Teil mit anderer Schichthoehe folgt (zwei Duesen: 0,4er mit 0,2 mm, 0,2er mit 0,1 mm). Jedes Segment
                # merkt sich die Hoehe, die fuer es gilt; sonst wuerden die Bahnen doppelt so breit gerechnet.
                line_layer_height = height_value
                height_events.append((len(end_x), line_layer_height))
                if in_layer_change_header:
                    in_layer_change_header = False
                    if layers_by_m73: pending_height = height_value
                    elif current_layer is not None and current_layer.get("h") is None: current_layer["h"] = height_value
            elif line.startswith("; start printing object, unique label id:"):
                try:
                    skipping = int(line.rsplit(":", 1)[1]) in skip
                except ValueError:
                    skipping = False
            elif line.startswith("; stop printing object"):
                skipping = False
            elif line.startswith("; MACHINE_END_GCODE_START"):
                # Endprogramm: Kopf wegfahren, Filament zurückziehen, Luft reinigen (dabei zweimal 180 s Wartezeit, von
                # denen der Drucker höchstens eine ausführt, und erst nach der Meldung "fertig"). Gehört nicht zur
                # letzten Schicht: Sie endet hier.
                finish_layer(); current_layer = None
            elif line.startswith("; CHANGE_LAYER"):
                in_layer_change_header = True
                if not layers_by_m73:
                    new_layer()
            elif line.startswith("; Z_HEIGHT:"):
                try:
                    z_value = float(line.split(":", 1)[1])
                except ValueError:
                    continue
                if layers_by_m73: pending_z = z_value
                elif current_layer is not None and current_layer["z"] is None: current_layer["z"] = z_value
            continue
        if skipping:
            continue
        if first_char == "T":             # Filamentwechsel; T255/T1000/T65535 sind Sonderbefehle (kein Filament)
            tool_text = line.split(";", 1)[0].strip()[1:]
            if tool_text.isdigit() and int(tool_text) < 64:
                tool = int(tool_text)
                tool_events.append((len(end_x), tool))
            continue
        if first_char != "G" and first_char != "M":
            continue
        # Haeufigster Sonderfall in Dateien mit wechselndem Tempo: eine Zeile, die nur den Vorschub setzt ("G1 F9546.793")
        if line.startswith("G1 F") and " " not in line[4:] and ";" not in line:
            try:
                feed = float(line[4:]) or feed
                continue
            except ValueError:
                pass
        # Schnellweg fuer die gewoehnliche Bewegungszeile ("G1 X174.24 Y186.713 E.0466", auch mit Z oder F): die grosse
        # Mehrheit aller Zeilen. Alles Ungewoehnliche (Kommentar in der Zeile, andere Buchstaben, relative Koordinaten,
        # absolute Extrusion) geht den allgemeinen Weg darunter, der dasselbe Ergebnis liefert.
        if absolute_xyz and not absolute_e and line.startswith("G1 ") and ";" not in line:
            target_x, target_y, target_z, extrusion, new_feed = x, y, z, 0.0, feed
            try:
                for token in line.split()[1:]:
                    letter = token[0]
                    if letter == "X": target_x = float(token[1:])
                    elif letter == "Y": target_y = float(token[1:])
                    elif letter == "E": extrusion = float(token[1:])
                    elif letter == "F": new_feed = float(token[1:]) or new_feed
                    elif letter == "Z": target_z = float(token[1:])
                    else: raise ValueError(token)
            except ValueError:
                pass                                   # weiter unten im allgemeinen Weg
            else:
                feed = new_feed
                if current_layer is not None and (target_x != x or target_y != y or target_z != z or extrusion):
                    if pending_wait or pending_stop:
                        waits[len(end_x)] = pending_wait
                        if pending_stop: stops.append(len(end_x))
                        pending_wait = 0.0; pending_stop = False
                    end_x.append(target_x); end_y.append(target_y); end_z.append(target_z); extruded_e.append(extrusion); move_speed.append(feed * feed_per_second)
                x, y, z = target_x, target_y, target_z
                continue
        command_text = line.split(";", 1)[0]
        command, _, arguments = command_text.partition(" ")
        if command in ("G1", "G0", "G2", "G3"):
            params = dict(_GCODE_PARAMETER.findall(arguments))
            if "F" in params:
                feed = float(params["F"]) or feed
            target_x = (float(params["X"]) if absolute_xyz else x + float(params["X"])) if "X" in params else x
            target_y = (float(params["Y"]) if absolute_xyz else y + float(params["Y"])) if "Y" in params else y
            target_z = (float(params["Z"]) if absolute_xyz else z + float(params["Z"])) if "Z" in params else z
            extrusion = 0.0
            if "E" in params:
                e_value = float(params["E"])
                extrusion = e_value - last_e if absolute_e else e_value
                if absolute_e:
                    last_e = e_value
            points = [(target_x, target_y)]
            if command in ("G2", "G3") and ("I" in params or "J" in params):
                # Kreisbogen in kurze Geraden zerlegen
                center_x, center_y = x + float(params.get("I", 0)), y + float(params.get("J", 0))
                radius = math.hypot(x - center_x, y - center_y)
                start_angle, end_angle = math.atan2(y - center_y, x - center_x), math.atan2(target_y - center_y, target_x - center_x)
                if command == "G2":
                    sweep = end_angle - start_angle
                    if sweep >= 0: sweep -= 2 * math.pi
                else:
                    sweep = end_angle - start_angle
                    if sweep <= 0: sweep += 2 * math.pi
                arc_steps = max(1, min(64, int(abs(sweep) * radius / 0.6)))
                points = [(center_x + radius * math.cos(start_angle + sweep * i / arc_steps),
                           center_y + radius * math.sin(start_angle + sweep * i / arc_steps)) for i in range(1, arc_steps)] + [(target_x, target_y)]
            speed = feed * feed_per_second
            step_count = len(points)
            for point_x, point_y in points:
                height_step, extrusion_step = (target_z - z) / step_count, extrusion / step_count
                # Eine Zeile ohne Weg (etwa "G1 F6000", das nur den Vorschub setzt) ist keine Bewegung. Bis 20.12.2026
                # zaehlte sie als Leerfahrt und beendete die Bahn: Druckdateien mit wechselndem Tempo hatten dadurch
                # hunderttausende Bahnanfaenge zu viel (flexy_ring: 535 612, je 1 ms macht das 9 Minuten).
                if current_layer is not None and (point_x != x or point_y != y or height_step or extrusion_step):
                    if pending_wait or pending_stop:
                        waits[len(end_x)] = pending_wait
                        if pending_stop: stops.append(len(end_x))
                        pending_wait = 0.0; pending_stop = False
                    if step_count > 1: arc_dz[len(end_x)] = height_step
                    end_x.append(point_x); end_y.append(point_y); end_z.append(target_z); extruded_e.append(extrusion_step); move_speed.append(speed)
                x, y = point_x, point_y
            z = target_z
        elif command == "M204":
            params = dict(_GCODE_PARAMETER.findall(arguments))
            if "S" in params: acceleration = float(params["S"]) or acceleration
            elif "P" in params: acceleration = float(params["P"]) or acceleration
            accel_events.append((len(end_x), acceleration))
            if "R" in params: limits["a_retract"] = float(params["R"]) or limits["a_retract"]
        elif command == "M73":
            if layers_by_m73 and arguments.lstrip().startswith("L"):
                new_layer()
            elif with_marks and current_layer is not None:
                mark = re.match(r"\s*P(\d+)\s+R(\d+)", arguments)
                if mark:
                    mark_positions.append((len(end_x), int(mark.group(1)), int(mark.group(2))))
        elif command in ("G4", "M400"):                # Wartezeit; die Bewegung kommt dabei zum Stillstand
            params = dict(_GCODE_PARAMETER.findall(arguments))
            pending_wait += float(params.get("S", 0)) + float(params.get("P", 0)) / 1000.0
            pending_stop = True
        elif command in ("M201", "M203", "M205"):      # Maschinenlimits: Beschleunigung, Geschwindigkeit, Ruck
            values = dict(re.findall(r"([XYZE])(-?\d*\.?\d+)", arguments))
            limit_key = {"M201": "a", "M203": "v", "M205": "j"}[command]
            for axis, letter in enumerate("XYZE"):
                if letter in values and float(values[letter]) > 0:
                    limits[limit_key][axis] = float(values[letter])
        elif command == "G90": absolute_xyz = True
        elif command == "G91": absolute_xyz = False
        elif command == "M82": absolute_e = True
        elif command == "M83": absolute_e = False
        elif command == "G92":
            params = dict(_GCODE_PARAMETER.findall(arguments))
            if "E" in params: last_e = float(params["E"])
    finish_layer()

    # Schichten ohne Hoehenangabe auffuellen
    last_z = 0.0
    for layer in layers:
        if layer["z"] is None:
            layer["z"] = last_z
        last_z = layer["z"]

    # Fuer den Browser ausduennen, falls noetig (aufsummierte Werte bleiben dabei gueltig).
    # Es faellt nur weg, was auf gerader Strecke liegt: ein Punkt, der von der Verbindung seiner Nachbarn hoechstens
    # `tolerance` abweicht (an der Aussenwand hoechstens VISIBLE_TOLERANCE) und dieselbe Linienart hat. Ecken und die kurzen Wendestuecke von Fuell-Linien bleiben erhalten -
    # sonst laufen parallele Linien schraeg ineinander.
    def count():
        return sum(len(path) // STRIDE for layer in layers for path in layer["paths"])
    tolerance, point_count, raw_point_count = 0.004, count(), None
    raw_point_count = point_count
    if point_count > MAX_POINTS:
        if progress: progress("ausduennen", None, None, moves_read)
        thinning = _PointTable(layers)
        while point_count > MAX_POINTS and tolerance < 0.2:
            point_count = thinning.thin(tolerance); tolerance *= 2
        # Notfalls (sehr grosse Drucke) auch die Aussenwand staerker
        visible_tolerance = VISIBLE_TOLERANCE * 2
        while point_count > MAX_POINTS_HARD and visible_tolerance < 0.4:
            point_count = thinning.thin(0.2, visible_tolerance); visible_tolerance *= 2
        thinning.write_back(layers)

    if xmin > xmax:
        xmin = ymin = 0.0; xmax = ymax = 1.0
    return {"layers": layers, "bbox": [round(xmin, 2), round(ymin, 2), round(xmax, 2), round(ymax, 2)],
            "height": layers[-1]["z"] if layers else 0, "points": point_count, "points_raw": raw_point_count, "slicer_time_s": _slicer_time(text), "slicer_total_s": _slicer_time(text, "total estimated time"),
            "limits": limits, "defaults": DEFAULTS, "corner": [limits["j"][0] * MACHINE["ecke"], limits["j"][0] * MACHINE["ecke"] * MACHINE_STEP], "acceleration": [ACC_LO, ACC_HI], "types": TIME_NAMES,
            "conditions": conditions}


def parse_archived(text, folder, with_marks=False):
    """Wie parse_gcode, fuer einen archivierten Druck: Wurden waehrend des Drucks Bauteile abgewaehlt (skips.jsonl im
    Archivordner), gelten ab der vermerkten Schicht die Werte ohne diese Bauteile."""
    model = parse_gcode(text, with_marks=with_marks)
    try:
        with open(os.path.join(folder, "skips.jsonl"), encoding="utf-8") as skips_file:
            skips = sorted((json.loads(line) for line in skips_file if line.strip()), key=lambda entry: entry["from_layer"])
    except (OSError, ValueError, KeyError):
        return model
    missing_from = {}                                   # Bauteil -> frueheste Schicht, ab der es fehlt
    for entry in skips:
        for object_id in entry["objects"]:
            missing_from.setdefault(object_id, entry["from_layer"])
    for start in sorted(set(missing_from.values())):
        partial = parse_gcode(text, skip=[object_id for object_id, from_layer in missing_from.items() if from_layer <= start], with_marks=with_marks)
        if len(partial["layers"]) == len(model["layers"]):
            model["layers"][start - 1:] = partial["layers"][start - 1:]
    return model


def features(layer, mode):
    """Anteile einer Schicht in der Reihenfolge der Gewichte: Grundzeit je Linienart, Eckenanteil, Bahnanfaenge,
    Beschleunigungsanteil, Anzahl kurzer Deckflaechen-Bahnen."""
    return list(layer["Ta"] if mode == "a" else layer["Tb"]) + [layer["As"] if mode == "a" else layer["Bd"], layer["P"],
                                                          0.0 if mode == "a" else layer.get("Ba", 0.0), layer.get("K", 0)]


def predict(shares, weights):
    return sum(share * weight for share, weight in zip(shares, weights))


def layer_time(layer, mode, weights):
    """Dauer einer Schicht mit den Gewichten weights."""
    return predict(features(layer, mode), weights)


# Einstellungen der Anpassung (Verfahren "b"). Der Server setzt FIT_OPTS aus data/formel.json, wenn der Benutzer auf
# der Seite eine durchgerechnete Variante übernommen hat (siehe optimieren.py). None = Werkseinstellung.
#   keep    : Stärke der Bremse Richtung Startwert (wirkt je Gewicht wie so viele zusätzliche Messungen)
#   gruppen : "einzeln" = ein Faktor je Linienart, "gruppen" = Wände / Flächen / Stützen+Sonstiges / Leerfahrten,
#             "eins" = ein gemeinsamer Faktor für alle Linienarten
#   ecken   : Eckentempo mitlernen (sonst fest auf dem Startwert)
#   beschl  : Beschleunigung mitlernen (sonst fest auf dem Startwert)
FIT_DEFAULT = {"keep": 3.0, "gruppen": "einzeln", "ecken": True, "beschl": True}
FIT_OPTS = None
_classes_of = lambda line_types: [line_type * SPEED_COUNT + speed_class for line_type in line_types for speed_class in range(SPEED_COUNT)]
FIT_GROUPS = {"einzeln": [[i] for i in range(NK)],
              "gruppen": [_classes_of([0, 1]), _classes_of([2, 3, 4, 5, 6]), _classes_of([7, 8]), _classes_of([9])],
              "eins": [list(range(NK))]}


def fit(rows, mode, keep=None, opts=None):
    """Wie _fit, aber robust: Schichten, die zur ersten Anpassung ueberhaupt nicht passen (mehr als 30 % und mehr
    als 3 s daneben), gelten als unerkannte Ausnahme und werden fuer die endgueltige Anpassung weggelassen."""
    if opts is None:
        opts = (FIT_OPTS if mode == "b" else None) or FIT_DEFAULT
    if keep is not None:
        opts = dict(opts, keep=keep)
    weights = _fit(rows, mode, opts)
    plausible = [row for row in rows if abs(predict(row[1], weights) - row[0]) <= max(0.30 * row[0], 3.0)]
    if len(plausible) < len(rows) and len(plausible) >= 3:
        weights = _fit(plausible, mode, opts)
    return weights


def _fit(rows, mode, opts=None):
    """Gewichte an gemessene Schichten anpassen (gewichtete kleinste Quadrate).
    rows: [(gemessene Dauer bei 100 % Tempo, Anteile shares), ...]
    Kurze Schichten zaehlen weniger (Messung nur auf ca. 1 s genau). Die Startwerte wirken je Gewicht wie `keep`
    zusaetzliche Schichten: Was selten vorkommt oder sich nicht von anderem trennen laesst, bleibt nahe am Startwert.
    opts (siehe FIT_DEFAULT): Linienarten koennen zu Gruppen mit gemeinsamem Faktor zusammengefasst und einzelne
    Anteile auf ihrem Startwert festgehalten werden. Mit der Werkseinstellung rechnet es wie frueher."""
    opts = opts or FIT_DEFAULT
    keep = float(opts.get("keep", 3.0))
    start_weights, bounds = DEFAULTS[mode], BOUNDS[mode]
    rows = [row for row in rows if row[0] >= 3]
    weight_count = len(start_weights)
    if not rows:
        return list(start_weights)
    # Spalten der Rechnung: je Gruppe von Linienarten eine, dazu die freien Zusatzanteile. Was fest ist, wird mit seinem
    # Startwert von der gemessenen Zeit abgezogen.
    columns = [list(group) for group in FIT_GROUPS.get(opts.get("gruppen", "einzeln"), FIT_GROUPS["einzeln"])]
    type_columns = len(columns)                                   # so viele Spalten sind Linienarten
    fixed = []
    tail = len(start_weights) - 4                               # dahinter: Ecken, Bahnanfang, Beschleunigung, kurze Deckflaechen-Bahn
    for i, free in ((tail, opts.get("ecken", True)), (tail + 1, True), (tail + 2, opts.get("beschl", True)), (tail + 3, True)):
        (columns if free else fixed).append([i] if free else i)
    column_count = len(columns)
    matrix = [[0.0] * column_count for _ in range(column_count)]; right_side = [0.0] * column_count
    for measured, shares in rows:
        row_weight = 1.0 / ((0.03 * measured) ** 2 + 0.36)
        for i in fixed:
            measured -= start_weights[i] * shares[i]
        column_values = [shares[column[0]] if len(column) == 1 else sum(shares[i] for i in column) for column in columns]
        for i in range(column_count):
            column_value = column_values[i]
            if not column_value:
                continue
            right_side[i] += row_weight * column_value * (measured if not fixed else measured)
            matrix_row = matrix[i]
            for j in range(column_count):
                if column_values[j]: matrix_row[j] += row_weight * column_value * column_values[j]
    # Linienarten, die kaum vorkommen, zusaetzlich am Startwert festhalten (sonst reisst ein Zufall sie weg)
    floor = 0.05 * sum(matrix[i][i] for i in range(type_columns)) / type_columns
    for i in range(column_count):
        coupled = mode == "b" and columns[i][0] in (tail, tail + 2) and [tail] in columns and [tail + 2] in columns       # eigene Bremse, siehe unten
        brake = (0.0 if coupled else keep) * matrix[i][i] / len(rows) + (floor if i < type_columns else 0.0) + 1e-9
        matrix[i][i] += brake; right_side[i] += brake * start_weights[columns[i][0]]
    # Eckentempo und Beschleunigung gekoppelt bremsen (siehe COUPLING_KEEP_COMMON): schwach, was beide gemeinsam vom
    # Startwert wegfuehrt, stark, was sie auseinanderfuehrt. Beide Startwerte sind 0.
    if mode == "b" and [tail] in columns and [tail + 2] in columns:
        corner_column, accel_column = columns.index([tail]), columns.index([tail + 2])
        size = (matrix[corner_column][corner_column] + matrix[accel_column][accel_column]) / 2 / len(rows)
        apart, common = COUPLING_KEEP_APART * size, COUPLING_KEEP_COMMON * size
        matrix[corner_column][corner_column] += apart + common / 4; matrix[accel_column][accel_column] += apart + common / 4
        matrix[corner_column][accel_column] += common / 4 - apart; matrix[accel_column][corner_column] += common / 4 - apart
    # Gauss mit Zeilentausch
    augmented = [matrix[i] + [right_side[i]] for i in range(column_count)]
    for pivot_column in range(column_count):
        pivot_row = max(range(pivot_column, column_count), key=lambda candidate: abs(augmented[candidate][pivot_column]))
        if abs(augmented[pivot_row][pivot_column]) < 1e-12:
            return list(start_weights)
        augmented[pivot_column], augmented[pivot_row] = augmented[pivot_row], augmented[pivot_column]
        for other_row in range(column_count):
            if other_row != pivot_column and augmented[other_row][pivot_column]:
                factor = augmented[other_row][pivot_column] / augmented[pivot_column][pivot_column]
                for entry_index in range(pivot_column, column_count + 1):
                    augmented[other_row][entry_index] -= factor * augmented[pivot_column][entry_index]
    weights = list(start_weights)
    for column_index, column in enumerate(columns):
        solved = augmented[column_index][column_count] / augmented[column_index][column_index]
        for i in column:
            weights[i] = solved
    return [round(min(max(weights[i], bounds[i][0]), bounds[i][1]), 5) for i in range(weight_count)]
