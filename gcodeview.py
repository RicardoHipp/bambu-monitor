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
Die Simulation liest Beschleunigung (M204), Achslimits (M201/M203) und Ruck (M205) aus dem G-Code.

Schicht:  {"z", "h": Schichthoehe, "Ta": [Grundzeit je Linienart, Verfahren a], "Tb": [dito, Verfahren b], "As", "Bd", "P",
           "paths", "pw": [Sollbreite je Bahn], "sw": [[tatsaechliche Breite je Segment] je Bahn], "vol": mm3}
Punkt:    [x, y, tA, segmente, tB, tBd, bahnanfaenge, linienart]   (Zeiten und Zaehler aufsummiert seit Schichtbeginn;
          linienart gilt fuer das Segment, das an diesem Punkt endet)
"""
import ftplib, io, json, math, os, re, socket, ssl, zipfile

MAX_POINTS = 420_000
# Eckentempo in der Simulation: Faktor auf den XY-Ruck aus dem G-Code (M205). Gerechnet wird mit beiden Werten,
# der Server mischt dazwischen. Am H3C gemessen (18.12.2026): 1.0 ist im Mittel 6.5 % zu langsam, 2.0 ohne Schieflage.
CF_LO, CF_HI = 1.0, 3.0
# Erste Schicht: Der Drucker ist dort an Ecken langsamer, als es für die übrigen Schichten gilt. Nachgerechnet am
# 19.12.2026 an fünf Drucken (H3C, erste Schicht mit 500 mm/s2): Die echte Dauer lag 5 bis 10 % über der Rechnung, und
# der Fehlbetrag war bei allen fast derselbe Anteil des Eckenanteils (0,41 bis 0,46). Deshalb zählt der Eckenanteil
# der ersten Schicht nur mit diesem Bruchteil. Ob der Drucker dort wirklich die Ecken oder die Beschleunigung anders
# behandelt, ist nicht bekannt - beides wirkt in der Rechnung fast gleich.
FIRST_CORNER = 0.45
# Beschleunigung: Der Drucker beschleunigt merklich schwaecher, als im G-Code steht (M204). Die Grundrechnung laeuft
# deshalb mit dem ACC_LO-fachen dieser Werte. Zusaetzlich wird mit den vollen Werten simuliert; der Unterschied ist ein
# eigener Anteil der Formel. Sein Gewicht stellt die Beschleunigung nach: 0 = das ACC_LO-fache des G-Code-Werts,
# 1 = der volle Wert, negativ = noch schwaecher. Nachgerechnet am 18.12.2026 an drei Drucken: mit diesem Anteil sinkt
# der Fehler ueber 10-Minuten-Fenster von 1,1 % auf 0,6 %; die Messungen ergaben 63 % und 73 % des G-Code-Werts.
ACC_LO = 0.7

# Linienarten (Bambu schreibt sie als "; FEATURE: ..." in den G-Code), zu Gruppen zusammengefasst
TYPES = ["Außenwand", "Innenwand", "Füllung", "Massive Füllung", "Deckfläche", "Brücke", "Lückenfüllung",
         "Stützen", "Sonstiges", "Leerfahrten"]
T_OTHER, T_TRAVEL, T_BRIDGE = 8, 9, 5
_FEATURE_TYPE = {"outer wall": 0, "overhang wall": 0, "floating vertical shell": 0, "inner wall": 1,
            "sparse infill": 2, "internal solid infill": 3, "bottom surface": 3, "top surface": 4, "ironing": 4,
            "bridge": 5, "internal bridge": 5, "gap infill": 6, "support": 7, "support interface": 7,
            "support transition": 7}
NT = len(TYPES)

# Feine Linienart je Bahnstueck, nur fuer die Ansicht "Linientyp" (Einfaerbung wie in Bambu Studio). Die Nummer ist die
# Stelle in dieser Liste; die Seite kennt dieselbe Reihenfolge (LINE_KINDS in web/index.html). Fuer die Zeitrechnung
# zaehlen weiter die groeberen TYPES.
LINE_KIND_FEATURES = ["inner wall", "outer wall", "overhang wall", "sparse infill", "internal solid infill", "top surface",
                      "bottom surface", "ironing", "bridge", "gap infill", "skirt", "brim", "support", "support interface",
                      "support transition", "prime tower", "custom"]
LINE_KIND_IRONING = LINE_KIND_FEATURES.index("ironing") if "ironing" in LINE_KIND_FEATURES else 7
LINE_KIND_CUSTOM = LINE_KIND_FEATURES.index("custom")
_FEATURE_LINE_KIND = dict({name: number for number, name in enumerate(LINE_KIND_FEATURES)},
                          **{"floating vertical shell": 1, "internal bridge": 8})

# Startwerte der Gewichte je Verfahren: alle Linienarten 1.0, dann [w1, w2, w3]. Verfahren b am 18.12.2026 aus drei
# PLA-Drucken am H3C bestimmt (240 Messungen, beide Profile gleich gewichtet): Eckenanteil 0.81, 1 ms je Bahnanfang.
# Verfahren b hat als dritten Wert das Gewicht des Beschleunigungsanteils; bei a ist er ohne Bedeutung (immer 0).
DEFAULTS = {"a": [1.0] * NT + [0.0034, 0.097, 0.0], "b": [1.0] * NT + [0.81, 0.001, 0.0]}
BOUNDS = {"a": [(0.6, 1.8)] * NT + [(0.0, 0.02), (0.0, 0.5), (0.0, 0.0)],
          "b": [(0.6, 1.8)] * NT + [(-0.5, 1.5), (0.0, 0.5), (-1.0, 1.5)]}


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
    mit demselben Namen überschreibt die alte Datei erst während der Vorbereitung."""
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


def fetch_gcode(ip, code, job_name, gcode_file):
    """Druckdatei vom Drucker laden und den G-Code der gedruckten Platte zurueckgeben (Text).
    Wirft RuntimeError mit einer verstaendlichen Meldung."""
    data, last_error = None, None
    for tls12 in (False, True):                  # zweiter Durchgang nur, wenn der erste an der Verbindung scheitert
        ftp = None
        try:
            ftp = _ftp_open(ip, code, tls12)
            for path in _file_candidates(job_name, gcode_file):
                buffer = io.BytesIO()
                try:
                    ftp.retrbinary("RETR " + path, buffer.write)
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
        raise RuntimeError("Druckdatei nicht auf dem Drucker gefunden (USB-Stick eingesteckt und "
                           "„Gesendete Dateien auf externem Speicher“ aktiv?)")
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
            "printer_model": setting("printer_model").strip('"')}


def _simulate(moves, limits, corner):
    """Bewegungssimulation einer Schicht (klassischer Planer mit Ruck, wie ihn auch der Slicer rechnet).
    moves: Liste [dx, dy, dz, de, feed_mm_s, acc, stop_before] -> Liste der Dauern je Bewegung."""
    move_count = len(moves)
    if not move_count:
        return []
    max_speed, max_accel = limits["v"], limits["a"]
    jerk = [limits["j"][0] * corner, limits["j"][1] * corner, limits["j"][2], limits["j"][3]]
    lengths = [0.0] * move_count; cruise_speeds = [0.0] * move_count; accels = [0.0] * move_count; entry_speeds = [0.0] * move_count
    axis_velocities = [None] * move_count
    previous = None
    for i, (dx, dy, dz, extrusion, feed, commanded_accel, stop_before) in enumerate(moves):
        length = math.sqrt(dx * dx + dy * dy + dz * dz)
        components = (dx, dy, dz, extrusion)
        if length <= 1e-9:
            length = abs(extrusion)
            components = (0.0, 0.0, 0.0, extrusion)
        if length <= 1e-9:
            lengths[i] = 0.0; axis_velocities[i] = (0.0, 0.0, 0.0, 0.0); previous = None if stop_before else previous
            continue
        speed, accel = feed, commanded_accel
        for axis in range(4):
            share = abs(components[axis]) / length
            if share * speed > max_speed[axis]: speed = max_speed[axis] / share
        for axis in range(4):
            share = abs(components[axis]) / length
            if share * accel > max_accel[axis]: accel = max_accel[axis] / share
        if extrusion < 0 or (extrusion != 0 and dx == 0 and dy == 0 and dz == 0):
            accel = min(accel, limits["a_retract"])
        lengths[i] = length; cruise_speeds[i] = speed; accels[i] = accel
        velocity = tuple(component / length * speed for component in components)
        axis_velocities[i] = velocity
        if previous is None or stop_before:
            entry_speeds[i] = 0.0
        else:
            previous_velocity = axis_velocities[previous]; previous_speed = cruise_speeds[previous]
            junction_speed = min(speed, previous_speed)
            previous_scale, current_scale = (junction_speed / previous_speed if previous_speed > 0 else 0), (junction_speed / speed if speed > 0 else 0)
            factor = 1.0
            for axis in range(4):
                leaving, entering = previous_velocity[axis] * previous_scale, velocity[axis] * current_scale
                if leaving > entering:
                    jump = (leaving - entering) if (entering > 0 or leaving < 0) else max(leaving, -entering)
                else:
                    jump = (entering - leaving) if (entering < 0 or leaving > 0) else max(-leaving, entering)
                if jump > jerk[axis]:
                    reduction = jerk[axis] / jump
                    if reduction < factor: factor = reduction
            entry_speeds[i] = junction_speed * factor
        previous = i
    # Rueckwaerts: so schnell einfahren, dass bis zur naechsten Bewegung abgebremst werden kann
    next_entry = 0.0
    for i in range(move_count - 1, -1, -1):
        if lengths[i] <= 0:
            continue
        brake_limit = math.sqrt(next_entry * next_entry + 2 * accels[i] * lengths[i])
        if entry_speeds[i] > brake_limit: entry_speeds[i] = brake_limit
        next_entry = entry_speeds[i]
    # Vorwaerts: Ausfahrgeschwindigkeit ist durch das Beschleunigen in der Bewegung begrenzt
    durations = [0.0] * move_count
    moving = [i for i in range(move_count) if lengths[i] > 0]
    for j, i in enumerate(moving):
        entry = entry_speeds[i]
        exit_speed = entry_speeds[moving[j + 1]] if j + 1 < len(moving) else 0.0
        reachable = math.sqrt(entry * entry + 2 * accels[i] * lengths[i])
        if exit_speed > reachable:
            exit_speed = reachable; entry_speeds[moving[j + 1]] = reachable
        speed, accel, length = cruise_speeds[i], accels[i], lengths[i]
        if entry > speed: entry = speed
        if exit_speed > speed: exit_speed = speed
        accel_distance, decel_distance = (speed * speed - entry * entry) / (2 * accel), (speed * speed - exit_speed * exit_speed) / (2 * accel)
        if accel_distance + decel_distance > length:
            peak_speed = math.sqrt(max((2 * accel * length + entry * entry + exit_speed * exit_speed) / 2, 0.0))
            durations[i] = (peak_speed - entry) / accel + (peak_speed - exit_speed) / accel
        else:
            durations[i] = (speed - entry) / accel + (speed - exit_speed) / accel + (length - accel_distance - decel_distance) / speed
    return durations


def parse_gcode(text, skip=()):
    """skip: Kennnummern von Bauteilen, die am Drucker abgewaehlt wurden ("Objekt ueberspringen"). Der Drucker
    uebergeht dann alles zwischen "M624 <Maske>" und "M625" dieses Bauteils, auch die Anfahrt; der Slicer schreibt
    die Kennnummer als Kommentar davor ("; start printing object, unique label id: N")."""
    skip = set(skip); skipping = False
    x = y = z = 0.0
    feed = 1800.0              # mm/min
    acceleration = 10000.0
    limits = {"v": [500.0, 500.0, 20.0, 30.0], "a": [20000.0, 20000.0, 500.0, 5000.0],
           "j": [9.0, 9.0, 1.0, 2.5], "a_retract": 5000.0}
    absolute_xyz, absolute_e, last_e = True, False, 0.0
    layers = []
    current_layer = None                 # aktuelle Schicht
    moves = []                 # Bewegungen der aktuellen Schicht fuer die Simulation
    records = []                  # je Bewegung: (x0, y0, x1, y1, zeichnen, dtA, wartezeit_davor, linienart)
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
    conditions = _conditions(text)
    filament_area = math.pi * (conditions["filament_diameter"] / 2) ** 2   # Querschnitt des Filaments, mm2
    xmin = ymin = 1e9; xmax = ymax = -1e9

    def finish_layer():
        nonlocal moves, records
        if current_layer is None:
            moves, records = [], []; return
        slowed_moves = [(move[0], move[1], move[2], move[3], move[4], move[5] * ACC_LO, move[6]) for move in moves]
        cautious_times, brisk_times = _simulate(slowed_moves, limits, CF_LO), _simulate(slowed_moves, limits, CF_HI)
        # so viel kuerzer waere die Schicht mit der vollen Beschleunigung aus dem G-Code (negativ)
        current_layer["Ba"] = round(sum(_simulate(moves, limits, CF_LO)) - sum(cautious_times), 3)
        feed_time = cautious_time = corner_delta = 0.0          # Weg/Vorschub, Simulation vorsichtig, Unterschied zu zuegig
        type_times_feed, type_times_sim = [0.0] * NT, [0.0] * NT
        segment_count = path_count = 0
        path = None
        path_width = None; segment_widths = None; segment_kinds = None; volume = 0.0
        layer_height = current_layer.get("h") or 0.2
        last_bead_height = None
        length_by_height = {}        # Bahnlaenge je Schichthoehe: die Hoehe mit der meisten Bahnlaenge gilt fuer die Schicht
        path_filament = 0
        corner_weight = FIRST_CORNER if len(layers) == 1 else 1.0       # erste Schicht: Ecken langsamer (siehe FIRST_CORNER)
        for (x0, y0, x1, y1, draw, feed_duration, wait, segment_type, width, extruded, filament, segment_kind, segment_layer_height), cautious, brisk in zip(
                records, cautious_times, brisk_times):
            if wait:
                feed_time += wait; cautious_time += wait; type_times_feed[T_TRAVEL] += wait; type_times_sim[T_TRAVEL] += wait
            if draw:
                if path is None:
                    path_count += 1; path_width = width; segment_widths = []; segment_kinds = []; path_filament = filament
                    path = [round(x0, 2), round(y0, 2), round(feed_time, 2), segment_count, round(cautious_time, 2),
                            round(corner_delta, 3), path_count, segment_type]
                # Tatsaechliche Breite dieses Segments aus der gefoerderten Filamentmenge (E-Wert): darin stecken
                # Flussrate, Zuschlaege je Bahnart und variable Breiten. Bahn = Rechteck mit runden Kanten;
                # Bruecken liegen als freier runder Faden.
                segment_length = math.hypot(x1 - x0, y1 - y0)
                # Glaetten meldet eine eigene, winzige Hoehe (z. B. 0,0228 mm). Die Bahn liegt aber auf der fertigen
                # Oberflaeche: Sie zaehlt mit der Hoehe der Bahnen davor und bestimmt die Schichthoehe nicht mit.
                if segment_kind == LINE_KIND_IRONING: segment_layer_height = last_bead_height
                else: last_bead_height = segment_layer_height
                if segment_layer_height and segment_type != T_BRIDGE and segment_kind != LINE_KIND_IRONING:
                    length_by_height[segment_layer_height] = length_by_height.get(segment_layer_height, 0.0) + segment_length
                cross_section = extruded * filament_area / segment_length
                volume += extruded * filament_area
                segment_width = math.sqrt(4 * cross_section / math.pi) if segment_type == T_BRIDGE else cross_section / (segment_layer_height or layer_height) + (segment_layer_height or layer_height) * 0.2146
                segment_widths.append(round(min(max(segment_width, 0.05), 3.0), 3)); segment_kinds.append(segment_kind)
                feed_time += feed_duration; cautious_time += cautious; corner_delta += (brisk - cautious) * corner_weight
                segment_count += 1; type_times_feed[segment_type] += feed_duration; type_times_sim[segment_type] += cautious
                path += (round(x1, 2), round(y1, 2), round(feed_time, 2), segment_count, round(cautious_time, 2),
                         round(corner_delta, 3), path_count, segment_type)
            else:
                if path and len(path) >= 2 * STRIDE:
                    current_layer["paths"].append(path); current_layer["pw"].append(path_width)
                    current_layer["sw"].append(segment_widths); current_layer["pf"].append(path_filament)
                    current_layer["sk"].append(segment_kinds)
                path = None
                feed_time += feed_duration; cautious_time += cautious; corner_delta += (brisk - cautious) * corner_weight
                type_times_feed[T_TRAVEL] += feed_duration; type_times_sim[T_TRAVEL] += cautious
        if path and len(path) >= 2 * STRIDE:
            current_layer["paths"].append(path); current_layer["pw"].append(path_width)
            current_layer["sw"].append(segment_widths); current_layer["pf"].append(path_filament)
            current_layer["sk"].append(segment_kinds)
        if length_by_height:      # z. B. 0,2 statt der 0,1 aus dem Schichtkopf, wenn in dieser Schicht nur das 0,2-mm-Teil druckt
            current_layer["h"] = max(length_by_height, key=length_by_height.get)
        current_layer["vol"] = round(volume, 2)                 # gefoerdertes Volumen dieser Schicht, mm3
        type_times_feed[T_TRAVEL] += pending_wait; type_times_sim[T_TRAVEL] += pending_wait
        current_layer.update(Ta=[round(value, 2) for value in type_times_feed], Tb=[round(value, 2) for value in type_times_sim],
                             As=segment_count, Bd=round(corner_delta, 3), P=path_count)
        moves, records = [], []

    def new_layer():
        nonlocal current_layer, pending_z, pending_height, pending_wait, pending_stop
        finish_layer()
        current_layer = {"z": pending_z, "h": pending_height, "Ta": [0.0] * NT, "Tb": [0.0] * NT, "As": 0, "Bd": 0.0, "P": 0,
               "paths": [], "pw": [], "sw": [], "pf": [], "sk": []}   # pw: Sollbreite je Bahn, sw: Breite je Segment, pf: Filament je Bahn, sk: feine Linienart je Segment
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
            elif line.startswith("; LINE_WIDTH:"):
                try:
                    line_width = float(line.split(":", 1)[1].replace(",", ".")) or line_width      # der Reinigungsturm schreibt "0,800000"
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
            continue
        if first_char != "G" and first_char != "M":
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
            speed = feed / 60.0
            step_count = len(points)
            for point_x, point_y in points:
                dx, dy, dz_step, extrusion_step = point_x - x, point_y - y, (target_z - z) / step_count, extrusion / step_count
                distance = math.hypot(dx, dy)
                if distance > 0:
                    duration = distance / speed
                elif dz_step or extrusion_step:
                    duration = (abs(dz_step) or abs(extrusion_step)) / speed
                else:
                    duration = 0.0
                if current_layer is not None:
                    draw = extrusion > 0 and distance > 0
                    moves.append((dx, dy, dz_step, extrusion_step, speed, acceleration, pending_stop))
                    records.append((x, y, point_x, point_y, draw, duration, pending_wait, line_type, line_width, extrusion_step, tool, line_kind, line_layer_height))
                    pending_wait = 0.0; pending_stop = False
                    if draw:
                        for bound_x, bound_y in ((x, y), (point_x, point_y)):
                            if bound_x < xmin: xmin = bound_x
                            if bound_x > xmax: xmax = bound_x
                            if bound_y < ymin: ymin = bound_y
                            if bound_y > ymax: ymax = bound_y
                x, y = point_x, point_y
            z = target_z
        elif command == "M204":
            params = dict(_GCODE_PARAMETER.findall(arguments))
            if "S" in params: acceleration = float(params["S"]) or acceleration
            elif "P" in params: acceleration = float(params["P"]) or acceleration
            if "R" in params: limits["a_retract"] = float(params["R"]) or limits["a_retract"]
        elif command == "M73":
            if layers_by_m73 and arguments.lstrip().startswith("L"):
                new_layer()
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
    # `tolerance` abweicht und dieselbe Linienart hat. Ecken und die kurzen Wendestuecke von Fuell-Linien bleiben erhalten -
    # sonst laufen parallele Linien schraeg ineinander.
    def count():
        return sum(len(path) // STRIDE for layer in layers for path in layer["paths"])
    tolerance, point_count, raw_point_count = 0.004, count(), None
    raw_point_count = point_count
    while point_count > MAX_POINTS and tolerance < 0.2:
        for layer in layers:
            thinned_paths, thinned_widths, thinned_kinds = [], [], []
            for path, widths, kinds in zip(layer["paths"], layer["sw"], layer["sk"]):
                kept = path[:STRIDE]; kept_widths = []; kept_kinds = []
                for i in range(STRIDE, len(path) - STRIDE, STRIDE):
                    j = i // STRIDE                # Punkt j; widths[j-1] = Breite des Segments, das an Punkt j endet
                    prev_x, prev_y = kept[-STRIDE], kept[-STRIDE + 1]
                    mid_x, mid_y, next_x, next_y = path[i], path[i + 1], path[i + STRIDE], path[i + STRIDE + 1]
                    dx, dy = next_x - prev_x, next_y - prev_y
                    chord = math.hypot(dx, dy)
                    deviation = abs((mid_x - prev_x) * dy - (mid_y - prev_y) * dx) / chord if chord > 1e-9 else math.hypot(mid_x - prev_x, mid_y - prev_y)
                    # der mittlere Punkt liegt zwischen dem vorigen und dem naechsten (kein Umkehrpunkt) und praktisch auf der Geraden
                    between = (mid_x - prev_x) * dx + (mid_y - prev_y) * dy >= 0 and (next_x - mid_x) * dx + (next_y - mid_y) * dy >= 0
                    if deviation > tolerance or not between or path[i + 7] != path[i + STRIDE + 7] or kinds[j - 1] != kinds[j] or abs(widths[j - 1] - widths[j]) > 0.03:
                        kept += path[i:i + STRIDE]; kept_widths.append(widths[j - 1]); kept_kinds.append(kinds[j - 1])
                kept += path[-STRIDE:]; kept_widths.append(widths[-1]); kept_kinds.append(kinds[-1])
                thinned_paths.append(kept); thinned_widths.append(kept_widths); thinned_kinds.append(kept_kinds)
            layer["paths"] = thinned_paths; layer["sw"] = thinned_widths; layer["sk"] = thinned_kinds
        point_count = count(); tolerance *= 2

    if xmin > xmax:
        xmin = ymin = 0.0; xmax = ymax = 1.0
    return {"layers": layers, "bbox": [round(xmin, 2), round(ymin, 2), round(xmax, 2), round(ymax, 2)],
            "height": layers[-1]["z"] if layers else 0, "points": point_count, "points_raw": raw_point_count, "slicer_time_s": _slicer_time(text), "slicer_total_s": _slicer_time(text, "total estimated time"),
            "limits": limits, "defaults": DEFAULTS, "corner": [CF_LO, CF_HI], "types": TYPES,
            "conditions": conditions}


def parse_archived(text, folder):
    """Wie parse_gcode, fuer einen archivierten Druck: Wurden waehrend des Drucks Bauteile abgewaehlt (skips.jsonl im
    Archivordner), gelten ab der vermerkten Schicht die Werte ohne diese Bauteile."""
    model = parse_gcode(text)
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
        partial = parse_gcode(text, skip=[object_id for object_id, from_layer in missing_from.items() if from_layer <= start])
        if len(partial["layers"]) == len(model["layers"]):
            model["layers"][start - 1:] = partial["layers"][start - 1:]
    return model


def features(layer, mode):
    """Anteile einer Schicht in der Reihenfolge der Gewichte: Grundzeit je Linienart, Eckenanteil, Bahnanfaenge,
    Beschleunigungsanteil."""
    return list(layer["Ta"] if mode == "a" else layer["Tb"]) + [layer["As"] if mode == "a" else layer["Bd"], layer["P"],
                                                          0.0 if mode == "a" else layer.get("Ba", 0.0)]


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
FIT_GROUPS = {"einzeln": [[i] for i in range(NT)],
              "gruppen": [[0, 1], [2, 3, 4, 5, 6], [7, 8], [9]],
              "eins": [list(range(NT))]}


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
    for i, free in ((NT, opts.get("ecken", True)), (NT + 1, True), (NT + 2, opts.get("beschl", True))):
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
        brake = keep * matrix[i][i] / len(rows) + (floor if i < type_columns else 0.0) + 1e-9
        matrix[i][i] += brake; right_side[i] += brake * start_weights[columns[i][0]]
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
