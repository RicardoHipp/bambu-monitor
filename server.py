"""Lokale Testseite fuer Bambu-Drucker - alles direkt vom Drucker, ohne Bambu-Plugin.

  Druckerdaten : MQTT  (Port 8883)  direkt vom Drucker
  Kamera       : RTSPS (Port 322)   direkt vom Drucker, nur auf Anfrage (ffmpeg -> MJPEG)
  3D-Ansicht   : Dateidienst (Port 6000) Druckdatei aus dem internen Speicher des Druckers, sonst FTPS (Port 990) vom
                 USB-Stick; G-Code in Schichten zerlegt
  IP-Adresse   : der Drucker meldet sich selbst im Heimnetz (UDP 2021)
  Zugangscode  : wahlweise per Bambu-Anmeldung (E-Mail + Code) aus dem Konto geholt
                 oder von Hand eingetragen

Die Bambu-Cloud wird nur gebraucht, um den Zugangscode zu holen. Laeuft die Anmeldung ab,
arbeitet die Seite mit dem gespeicherten Code weiter.

Vertraulich (nur lokal in data/): printers.json (Zugangscode), api_token.json (Anmeldung).

Start:  .venv\\Scripts\\python server.py      ->  http://127.0.0.1:8765
"""
import gzip, hashlib, json, logging, logging.handlers, math, os, re, shutil, socket, ssl, subprocess, threading, time
import sys
import urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import paho.mqtt.client as mqtt

import camera as camlib
import details
import gcodeview
import optimieren
import uhr
import vorbereitung
import zeitraffer

# Programmdateien (web/) und Daten liegen getrennt, damit das Programm auch als verpackte Windows-App laeuft:
#   BASE  Programmdateien. In der verpackten App der Ordner, in den sie sich entpackt.
#   ROOT  Daten (Zugang, Lerngedaechtnis, Protokoll, Archiv). Beim Start aus dem Quelltext der Projektordner, in der
#         verpackten App der Ordner BambuMonitor unter %LOCALAPPDATA%. Mit der Umgebungsvariable BAMBU_DATEN frei waehlbar.
FROZEN = bool(getattr(sys, "frozen", False))
BASE = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("BAMBU_DATEN") or (os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "BambuMonitor")
                                         if FROZEN else os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
PRINTERS_FILE = os.path.join(DATA_DIR, "printers.json")
TOKEN_FILE = os.path.join(DATA_DIR, "api_token.json")
LEARN_FILE = os.path.join(DATA_DIR, "learning.json")     # Lerngedaechtnis: gemessene Schichten aller Drucke
LOG_DIR = os.path.join(ROOT, "logs")
ARCHIVE_DIR = os.path.join(ROOT, "archive")              # je Druck: G-Code + Zeitleiste aller Schichten (zum Nachrechnen)
# Auf welcher Adresse der Server lauscht. Standard: nur dieser Rechner. Für den Betrieb auf einem eigenen Gerät im
# Heimnetz (z. B. Container) BAMBU_HOST=0.0.0.0 setzen - die Seite ist dann für jeden im Heimnetz ohne Anmeldung offen.
HOST = os.environ.get("BAMBU_HOST") or "127.0.0.1"
PORT = int(os.environ.get("BAMBU_PORT") or 8765)     # ist er belegt, nimmt die App den naechsten freien
API = "https://api.bambulab.com"   # Bambu-Konto (weltweit ausser China)
# Kennung gegenüber dem Bambu-Konto: der eigene Name mit Verweis auf das Projekt, nicht die Kennung eines Bambu-Programms
# (so halten es auch ha-bambulab und Bambuddy).
USER_AGENT = "BambuMonitor/1.0 (+https://github.com/RicardoHipp/bambu-monitor)"
FFMPEG = shutil.which("ffmpeg") or os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Microsoft\WinGet\Links\ffmpeg.exe")

# ---------------------------------------------------------------- Log (logs/server.log, ohne Zugangsdaten)
os.makedirs(LOG_DIR, exist_ok=True)
log = logging.getLogger("bambu")
log.setLevel(logging.INFO)
_log_format = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
_log_file_handler = logging.handlers.RotatingFileHandler(os.path.join(LOG_DIR, "server.log"), maxBytes=1_000_000, backupCount=5, encoding="utf-8")
_log_file_handler.setFormatter(_log_format); log.addHandler(_log_file_handler)
for _stream in (sys.stdout, sys.stderr):           # Windows-Konsole: Umlaute und Sonderzeichen nicht zum Fehler machen
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
if sys.stdout is not None:                         # die verpackte App hat kein Konsolenfenster
    _log_stream_handler = logging.StreamHandler(sys.stdout); _log_stream_handler.setFormatter(_log_format); log.addHandler(_log_stream_handler)

lock = threading.RLock()
printers = {}     # serial -> {"name","model","ip","code"(geheim),"print":{},"conn":str,"last_msg":float}
clients = {}      # serial -> (mqtt-Client, ip, code)
active_camera_streams = {}   # serial -> Anzahl laufender Kamera-Streams
cloud = {"status": "nicht angemeldet"}
learn = {"contexts": {}, "lead": {}, "dirty": False}   # Bedingungen (Drucker|Material|Duese|Profil|Tempo) -> gemessene Schichten
STATIC_FILES = ("/realistisch.js", "/three.module.min.js")      # was der Server ausser der Seite selbst aus web/ ausliefert
MAX_OBS = 6000           # Messungen (Abschnitte) je Druckbedingung


# ---------------------------------------------------------------- Speicherung

def load_printers():
    try:
        with open(PRINTERS_FILE, encoding="utf-8") as file:
            saved = json.load(file)
    except (OSError, ValueError):
        return
    with lock:
        for serial, entry in saved.items():
            printers[serial] = {"name": entry.get("name", serial), "model": entry.get("model", ""), "ip": entry.get("ip", ""),
                                "code": entry.get("code", ""), "print": {}, "conn": "startet", "last_msg": 0}


def save_printers():
    os.makedirs(DATA_DIR, exist_ok=True)
    with lock:
        to_save = {serial: {field: printer.get(field, "") for field in ("name", "model", "ip", "code")} for serial, printer in printers.items()}
    with open(PRINTERS_FILE, "w", encoding="utf-8") as file:
        json.dump(to_save, file, indent=1)


def set_printer(serial, **fields):
    """Drucker anlegen/aktualisieren und die Verbindung bei Bedarf neu aufbauen."""
    with lock:
        printer = printers.setdefault(serial, {"name": serial, "model": "", "ip": "", "code": "",
                                         "print": {}, "conn": "startet", "last_msg": 0})
        changed = False
        for field, value in fields.items():
            if value and printer.get(field) != value:
                printer[field] = value; changed = True
    if changed:
        save_printers()
        ensure_client(serial)


def probe_printer(ip, code, wait=6.0):
    """Prueft Eingaben, bevor ein Drucker eingetragen wird, und ermittelt seine Seriennummer selbst.
    Rueckgabe (seriennummer, fehlertext): Der Drucker nimmt die Verbindung auch mit falscher Seriennummer an und
    schweigt dann - deshalb wird sie nicht geglaubt, sondern beim Drucker abgelesen: Er meldet sich unter
    "device/<Seriennummer>/report", und ein Abo mit Platzhalter liefert genau dieses Thema."""
    tls_context = ssl.create_default_context(); tls_context.check_hostname = False; tls_context.verify_mode = ssl.CERT_NONE
    try:
        socket.create_connection((ip, 8883), timeout=5).close()
    except (OSError, ValueError):
        return None, "Unter dieser IP-Adresse antwortet kein Bambu-Drucker. Bitte die Adresse prüfen; Rechner und Drucker müssen im selben Netz sein."
    result = {"rc": None, "serial": None}
    done = threading.Event()

    def on_connect(client, userdata, flags, reason_code, properties=None):
        result["rc"] = reason_code
        if getattr(reason_code, "is_failure", False):
            done.set()
        else:
            client.subscribe("device/+/report")

    def on_message(client, userdata, message):
        topic_parts = message.topic.split("/")
        if len(topic_parts) == 3 and topic_parts[0] == "device" and topic_parts[1]:
            result["serial"] = topic_parts[1]; done.set()

    mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"bambu-pruefung-{os.getpid()}")
    mqtt_client.username_pw_set("bblp", code); mqtt_client.tls_set_context(tls_context)
    mqtt_client.on_connect, mqtt_client.on_message = on_connect, on_message
    try:
        mqtt_client.connect(ip, 8883, 30); mqtt_client.loop_start(); done.wait(wait)
    except (OSError, ValueError):
        return None, "Die Verbindung zum Drucker ist fehlgeschlagen. Bitte die IP-Adresse prüfen."
    finally:
        try:
            mqtt_client.loop_stop(); mqtt_client.disconnect()
        except Exception:
            pass
    if result["serial"]:
        return result["serial"], ""
    if result["rc"] is None or getattr(result["rc"], "is_failure", False):
        return None, "Der Drucker lehnt den Zugangscode ab. Bitte den Code am Druckerbildschirm nachsehen (Groß- und Kleinschreibung beachten)."
    return None, ""            # verbunden, aber noch keine Meldung: Seriennummer laesst sich nicht ablesen


# ---------------------------------------------------------------- Drucker: MQTT

def merge(target, source):
    for key, value in source.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            merge(target[key], value)
        else:
            target[key] = value


FORCE_REARCHIVE = {}      # Auftragsschlüssel, deren archivierter G-Code beim nächsten Laden ersetzt werden soll


# Zwischenspeicher fuer eingelesene Druckdateien: Das Einlesen (Bahnen, Bewegungsrechnung, Ausduennen) dauert bei
# grossen Dateien viele Sekunden. Das fertige Modell wird deshalb unter dem Fingerabdruck des G-Codes abgelegt. Nach
# einem Neustart des Servers mitten im Druck oder beim naechsten Druck derselben Datei wird es von dort gelesen.
# Zum Namen gehoert der Fingerabdruck von gcodeview.py: Aendert sich das Einlesen, gilt nichts Altes mehr.
MODEL_CACHE_DIR = os.path.join(DATA_DIR, "modelle")
MODEL_CACHE_KEEP = 24                                      # so viele Modelle bleiben liegen (die zuletzt benutzten)
try:
    with open(gcodeview.__file__, "rb") as parser_source:
        PARSER_STAMP = hashlib.sha1(parser_source.read()).hexdigest()[:10]
except OSError:                                            # Quelltext nicht lesbar (verpackte App): ohne Zwischenspeicher
    PARSER_STAMP = None


def model_prepared(gcode_text, progress=None):
    """Modell einer Druckdatei: (Modell, dasselbe als gepacktes JSON fuer den Browser, kam es aus dem Zwischenspeicher).
    progress: fuer die Ladeanzeige, siehe gcodeview.parse_gcode; dazu ("zwischenspeicher", ...) und ("packen", ...)."""
    cache_path = None
    if PARSER_STAMP:
        cache_path = os.path.join(MODEL_CACHE_DIR, f'{hashlib.sha1(gcode_text.encode("utf-8", "replace")).hexdigest()}-{PARSER_STAMP}.json.gz')
        try:
            with open(cache_path, "rb") as cache_file:
                compressed_model = cache_file.read()
            if progress: progress("zwischenspeicher", None, None, None)
            model = json.loads(gzip.decompress(compressed_model))
            os.utime(cache_path)                           # zuletzt benutzt: bleibt beim Aufraeumen am laengsten
            return model, compressed_model, True
        except (OSError, ValueError, EOFError):
            pass
    model = gcodeview.parse_gcode(gcode_text, with_marks=True, progress=progress)
    if progress: progress("packen", None, None, None)
    compressed_model = gzip.compress(json.dumps(model, separators=(",", ":")).encode(), 5)
    if cache_path and model["layers"]:
        try:
            os.makedirs(MODEL_CACHE_DIR, exist_ok=True)
            with open(cache_path + ".teil", "wb") as cache_file:
                cache_file.write(compressed_model)
            os.replace(cache_path + ".teil", cache_path)
            stored = sorted((os.path.join(MODEL_CACHE_DIR, name) for name in os.listdir(MODEL_CACHE_DIR) if name.endswith(".json.gz")), key=os.path.getmtime)
            for outdated in stored[:-MODEL_CACHE_KEEP]:
                os.remove(outdated)
        except OSError as error:
            log.warning("Zwischenspeicher für Druckdateien nicht beschreibbar: %s", error)
    return model, compressed_model, False


# Ladeanzeige: Wie weit das Laden der Druckdatei ist, steht je Drucker in printer["model_progress"] und geht mit dem
# Zustand an die Seite. Schritte: 1 warten auf die Datei, 2 holen, 3 einlesen, 4 Punkte ausduennen, 5 packen.
LOAD_STEPS = 5
_progress_last = {}


def load_progress(serial, step, label, done=None, total=None, unit="", detail="", restart=False):
    """Stand des Ladens merken. Innerhalb eines Schritts hoechstens alle 0,15 s (das Holen meldet tausende Bloecke)."""
    now = time.time()
    last = _progress_last.get(serial)
    if last and last[0] == step and now - last[1] < 0.15 and not (total and done == total):
        return
    _progress_last[serial] = (step, now)
    with lock:
        printer = printers.get(serial)
        if printer is None:
            return
        previous = printer.get("model_progress") or {}
        printer["model_progress"] = {"step": step, "steps": LOAD_STEPS, "label": label, "done": done, "total": total, "unit": unit, "detail": detail,
                                     "started": now if restart or not previous.get("started") else previous["started"]}


def archive_write_gcode(path, text):
    """G-Code gepackt ablegen; erst unter anderem Namen, damit nie eine halbe Datei unter dem richtigen liegt."""
    try:
        with gzip.open(path + ".teil", "wt", encoding="utf-8", newline="\n") as file:
            file.write(text)
        os.replace(path + ".teil", path)
    except OSError as error:
        log.warning("Archiv: G-Code konnte nicht abgelegt werden: %s", error)


def archive_open(serial, job, key, text, model):
    """Legt den Archivordner eines Drucks an (oder findet ihn nach einem Neustart wieder) und gibt ihn zurueck.
    Inhalt: plate.gcode.gz (der G-Code), meta.json (Auftrag, Bedingungen), layers.jsonl (eine Zeile je Schicht)."""
    try:
        os.makedirs(ARCHIVE_DIR, exist_ok=True)
        for name in os.listdir(ARCHIVE_DIR):
            if name.endswith("_" + key) and os.path.isdir(os.path.join(ARCHIVE_DIR, name)):
                archive_dir = os.path.join(ARCHIVE_DIR, name)
                # Derselbe Auftrag, aber anderer G-Code (die Datei wurde auf dem Drucker ersetzt): im Archiv austauschen
                gcode_hash, meta_path = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest(), os.path.join(archive_dir, "meta.json")
                try:
                    meta = json.load(open(meta_path, encoding="utf-8"))
                except (OSError, ValueError):
                    meta = {"job": job, "key": key, "printer": serial, "created": int(time.time())}
                if meta.get("gcode_sha1") != gcode_hash:
                    previous_hash = meta.get("gcode_sha1")
                    if previous_hash or meta.get("layers") != len(model["layers"]) or meta.get("slicer_time_s") != model.get("slicer_time_s") \
                            or not os.path.exists(os.path.join(archive_dir, "plate.gcode.gz")) or os.path.getsize(os.path.join(archive_dir, "plate.gcode.gz")) < 100 or FORCE_REARCHIVE.pop(key, None):
                        with gzip.open(os.path.join(archive_dir, "plate.gcode.gz"), "wt", encoding="utf-8", newline="\n") as file:
                            file.write(text)
                        log.info("Archiv: G-Code von %s ersetzt", name)
                    meta.update(gcode_sha1=gcode_hash, conditions=model["conditions"], layers=len(model["layers"]), slicer_time_s=model.get("slicer_time_s"))
                    with open(meta_path, "w", encoding="utf-8") as file:
                        json.dump(meta, file, ensure_ascii=False, indent=1)
                return archive_dir
        safe_name = re.sub(r"[^\w\-. ]", "_", job).strip()[:60] or "druck"
        archive_dir = os.path.join(ARCHIVE_DIR, f'{time.strftime("%Y%m%d-%H%M%S")}_{safe_name}_{key}')
        os.makedirs(archive_dir)
        # Das Packen des G-Codes dauert bei grossen Dateien Sekunden und haelt sonst das Laden auf: im Hintergrund
        threading.Thread(target=archive_write_gcode, args=(os.path.join(archive_dir, "plate.gcode.gz"), text), daemon=True).start()
        with open(os.path.join(archive_dir, "meta.json"), "w", encoding="utf-8") as file:
            json.dump({"job": job, "key": key, "printer": serial, "created": int(time.time()),
                       "gcode_sha1": hashlib.sha1(text.encode("utf-8", "replace")).hexdigest(),
                       "conditions": model["conditions"], "layers": len(model["layers"]),
                       "slicer_time_s": model.get("slicer_time_s")}, file, ensure_ascii=False, indent=1)
        log.info("Druck archiviert: %s", os.path.relpath(archive_dir, ROOT))
        return archive_dir
    except OSError as error:
        log.warning("Archiv konnte nicht angelegt werden: %s", error)
        return None


def job_key(print_state):
    return hashlib.sha1(f'{print_state.get("subtask_name")}|{print_state.get("gcode_file")}|{print_state.get("subtask_id")}'.encode()).hexdigest()[:12]


def record_raw(printer, message):
    """Schreibt jede Meldung des Druckers mit Empfangszeit mit (messages.jsonl im Archivordner des Drucks).
    Solange der Ordner noch nicht existiert (Vorbereitung, Druckdatei noch nicht geladen), wird zwischengespeichert.
    Damit laesst sich spaeter alles nachrechnen, auch mit Fragen, die heute noch keiner stellt. Aufruf unter lock."""
    print_state = printer["print"]
    if print_state.get("gcode_state") not in ("RUNNING", "PAUSE", "PREPARE") and not printer.get("raw_tail", 0) > time.time():
        return
    if print_state.get("gcode_state") in ("RUNNING", "PAUSE", "PREPARE"):
        printer["raw_tail"] = time.time() + 120          # nach Druckende noch zwei Minuten mitschreiben (Abkuehlen, Endzustand)
        key = job_key(print_state)
        if key != printer.get("raw_key"):
            raw_close(printer)
            printer["raw_key"], printer["raw_dir"], printer["raw_buf"] = key, None, []
    line = json.dumps({"t": round(time.time(), 3), "m": message}, ensure_ascii=False, separators=(",", ":"))
    raw_file = printer.get("raw_fh")
    if raw_file:
        try:
            raw_file.write(line + "\n")
            if time.time() - printer.get("raw_flush", 0) > 20:        # regelmaessig auf die Platte, damit bei einem Absturz wenig fehlt
                raw_file.flush(); printer["raw_flush"] = time.time()
        except (OSError, ValueError):
            pass
    else:
        pending_lines = printer.setdefault("raw_buf", [])
        if len(pending_lines) < 30000:
            pending_lines.append(line)


def raw_close(printer):
    raw_file = printer.pop("raw_fh", None)
    if raw_file:
        try:
            raw_file.close()
        except OSError:
            pass


def raw_attach(printer, key, archive_dir):
    """Archivordner steht fest: Zwischengespeichertes hineinschreiben, ab jetzt direkt dorthin (messages.jsonl.gz,
    komprimiert: der Drucker schickt oft den vollen Zustand, unkomprimiert waeren das ueber 100 MB je Druck).
    Aufruf unter lock."""
    if not archive_dir or printer.get("raw_key") != key:
        return
    raw_close(printer)
    try:
        raw_file = gzip.open(os.path.join(archive_dir, "messages.jsonl.gz"), "at", encoding="utf-8", compresslevel=6)
        plain_path = os.path.join(archive_dir, "messages.jsonl")              # aeltere, unkomprimierte Aufzeichnung uebernehmen
        if os.path.isfile(plain_path):
            with open(plain_path, encoding="utf-8") as plain_file:
                shutil.copyfileobj(plain_file, raw_file)
            os.remove(plain_path)
        pending_lines, printer["raw_buf"] = printer.get("raw_buf") or [], []
        if pending_lines:
            raw_file.write("\n".join(pending_lines) + "\n")
        raw_file.flush()
        printer["raw_fh"], printer["raw_dir"], printer["raw_flush"] = raw_file, archive_dir, time.time()
    except OSError as error:
        log.warning("Rohaufzeichnung nicht möglich: %s", error)


def archive_layer(printer, record):
    archive_dir = printer.get("archive")
    if not archive_dir:
        return
    try:
        with open(os.path.join(archive_dir, "layers.jsonl"), "a", encoding="utf-8") as file:
            file.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


LEARN_VERSION = 5        # 5: Eckentempo und Beschleunigung ab den Werten der Druckdatei, gekoppelt gelernt (4: Bewegungsrechnung mit Regel fuer Ecken und Kurven, 3: Abschnitte von Messpunkt zu Messpunkt, Grundzeit je Linienart und Tempo-Klasse, 2: je Linienart, 1: ganze Schichten)


def learn_load():
    """Lerngedaechtnis laden. Eine Datei einer aelteren Art (Messungen ganzer Schichten, andere Formel) wird
    beiseitegelegt und nicht uebernommen: Dann beginnt das Lernen neu."""
    stored = None
    try:
        with open(LEARN_FILE, encoding="utf-8") as file:
            stored = json.load(file)
    except (OSError, ValueError):
        stored = None
    if stored is not None and stored.get("version") != LEARN_VERSION:
        try:
            aside = LEARN_FILE + (".schichten.alt" if stored.get("version") in (None, 1) else f'.v{stored.get("version")}.alt')
            os.replace(LEARN_FILE, aside)
            log.info("Lerngedächtnis einer älteren Art beiseitegelegt als %s; das Lernen beginnt neu", os.path.basename(aside))
        except OSError as error:
            log.warning("Altes Lerngedächtnis nicht beiseitelegbar: %s", error)
        stored = None
    stored = stored or {}
    learn["contexts"] = stored.get("contexts") or {}
    learn["preparation"] = stored.get("preparation") or {}       # je Drucker: Dauer der Schritte der Vorbereitung (siehe vorbereitung.py)
    learn["changes"] = stored.get("changes") or {"seconds": 0.0, "count": 0}      # gemessene Unterbrechungen je Filamentwechsel (siehe track_times)
    learn["lead"] = {serial: entry for serial, entry in (stored.get("lead") or {}).items()
                     if isinstance(entry, dict) and len(entry.get("sums") or []) == len(gcodeview.LEAD_CANDIDATES_MM)}
    # Messungen mit einer anderen Zahl von Formel-Anteilen stammen von einer aelteren Formel und passen nicht mehr
    expected_length, dropped = len(gcodeview.DEFAULTS["b"]), 0
    for context in learn["contexts"].values():
        for list_name in ("obs", "first"):
            matching = [observation for observation in context.get(list_name, []) if len(observation.get("b", [])) == expected_length]
            dropped += len(context.get(list_name, [])) - len(matching); context[list_name] = matching
    if dropped:
        learn["dirty"] = True
        log.warning("Lerngedächtnis: %d Messungen einer älteren Formel verworfen", dropped)
    segment_count = sum(len(context["obs"]) for context in learn["contexts"].values())
    log.info("Lerngedächtnis geladen: %d Abschnitte aus %d Bedingungen", segment_count, len(learn["contexts"]))


def learn_saver():
    while True:
        time.sleep(15)
        with lock:
            if not learn["dirty"]:
                continue
            serialized = json.dumps({"version": LEARN_VERSION, "types": gcodeview.TIME_NAMES, "contexts": learn["contexts"], "changes": learn.get("changes"), "lead": learn.get("lead"),
                                     "preparation": learn.get("preparation")})
            learn["dirty"] = False
        temp_path = LEARN_FILE + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as file:
            file.write(serialized)
        os.replace(temp_path, LEARN_FILE)


def context_of(serial, printer):
    """Bedingungen, unter denen gelernt wird. Verschiedene Materialien, Profile oder Tempostufen werden getrennt."""
    conditions = (printer.get("gmodel") or {}).get("conditions") or {}
    speed_level = printer["print"].get("spd_lvl") or 2
    key = f'{serial}|{conditions.get("material", "?")}|{conditions.get("nozzle", "?")}|{conditions.get("profile", "?")}|T{speed_level}'
    label = f'{conditions.get("material", "?")}, Düse {conditions.get("nozzle", "?")} mm, {conditions.get("profile", "?")}, Tempo {details.SPEED.get(speed_level, speed_level)}'
    return key, label


# ---------------------------------------------------------------- Formel mit den gelernten Messungen durchrechnen
# Knopf auf der Seite ("Schätzung prüfen"): rechnet alle Varianten der Anpassung an den gelernten Messungen durch
# (optimieren.py) und zeigt, welche am besten vorhergesagt hätte. Übernimmt der Benutzer eine, steht sie in
# data/formel.json und gilt ab sofort für das Lernen (gcodeview.FIT_OPTS).
FORMEL_FILE = os.path.join(DATA_DIR, "formel.json")
optim = {"status": "nie", "done": 0, "total": 0, "result": None, "t": None}


def load_formel():
    try:
        with open(FORMEL_FILE, encoding="utf-8") as file:
            saved_options = json.load(file).get("opts")
        if isinstance(saved_options, dict) and saved_options.get("gruppen") in gcodeview.FIT_GROUPS:
            gcodeview.FIT_OPTS = dict(gcodeview.FIT_DEFAULT, **{option: saved_options[option] for option in gcodeview.FIT_DEFAULT if option in saved_options})
            log.info("Formel-Einstellung geladen: %s", optimieren.label(gcodeview.FIT_OPTS))
    except (OSError, ValueError):
        pass


def optimize_start():
    with lock:
        if optim["status"] == "läuft":
            return False, "Die Rechnung läuft schon."
        contexts_snapshot = {key: {"label": context.get("label", key), "obs": list(context.get("obs", []))} for key, context in learn["contexts"].items()}
        optim.update(status="läuft", done=0, total=len(optimieren.variants()), result=None)

    def work():
        try:
            result = optimieren.run(contexts_snapshot, gcodeview.FIT_OPTS, lambda done, total: optim.update(done=done, total=total))
            with lock:
                optim.update(status="fertig", result=result, t=time.strftime("%d.%m.%Y %H:%M"))
            log.info("Formel durchgerechnet: %d Varianten an %d Messungen | %s", len(result["rows"]) - 1,
                     result["data"]["obs"], result["advice"])
        except Exception as error:
            log.exception("Durchrechnen der Formel fehlgeschlagen")
            with lock:
                optim.update(status="fehler", result={"advice": f"Die Rechnung ist fehlgeschlagen ({type(error).__name__})."})
    threading.Thread(target=work, daemon=True).start()
    return True, "Rechnung gestartet."


def optimize_apply(variant_id):
    """Variante übernehmen (Nummer aus dem letzten Ergebnis) oder mit "werk" zur Werkseinstellung zurück."""
    with lock:
        if variant_id == "werk":
            opts = None
        else:
            row = next((candidate for candidate in ((optim.get("result") or {}).get("rows") or []) if candidate.get("opts") and str(candidate["id"]) == str(variant_id)), None)
            if not row:
                return False, "Diese Variante gibt es im letzten Ergebnis nicht. Bitte neu durchrechnen."
            opts = dict(row["opts"])
        gcodeview.FIT_OPTS = opts
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(FORMEL_FILE, "w", encoding="utf-8") as file:
                json.dump({"opts": opts, "t": time.strftime("%Y-%m-%d %H:%M:%S")}, file, ensure_ascii=False, indent=1)
        except OSError:
            return False, "Die Einstellung konnte nicht gespeichert werden."
        # laufende Drucke gleich mit der neuen Einstellung weiterrechnen lassen
        for serial, printer in printers.items():
            if printer.get("gmodel") and printer.get("w"):
                printer["w"]["b"] = gcodeview.fit(context_rows(context_of(serial, printer)[0], "b"), "b")
        if optim.get("result"):
            optim["result"]["current"] = None if opts is None else int(variant_id)
            if opts is None:
                defaults = gcodeview.FIT_DEFAULT
                optim["result"]["current"] = next((candidate["id"] for candidate in optim["result"]["rows"] if candidate.get("opts") and all(candidate["opts"][option] == defaults[option] for option in defaults)), None)
    text = optimieren.label(opts or gcodeview.FIT_DEFAULT)
    log.info("Formel-Einstellung übernommen: %s", text)
    return True, "Übernommen: " + text


def context_rows(key, mode):
    """Messungen einer Druckbedingung fuer die Anpassung. Gemessen wird nur noch fuer die Bewegungssimulation ("b")."""
    return [(observation["y"], observation[mode]) for observation in (learn["contexts"].get(key) or {}).get("obs", []) if mode in observation]


def describe_change(mode, weights_before, weights_after, features, speed):
    """Kurztext fuers Log: welche Gewichte sich merklich geaendert haben (Wirkung auf eine Schicht wie diese)."""
    term_names = (gcodeview.TYPES if mode == "a" else gcodeview.TIME_NAMES) + [("Zuschlag je Ecke" if mode == "a" else "Eckentempo"), "Zeit je Bahnanfang", "Beschleunigung", "Zeit je kurzer Deckflächen-Bahn"]
    effects = sorted(((abs((weights_after[index] - weights_before[index]) * features[index]) / speed, index) for index in range(min(len(weights_before), len(weights_after), len(features)))), reverse=True)
    # Ein Anteil ohne Namen (die Formel ist gewachsen, diese Liste nicht) darf die Auswertung der Schicht nicht abbrechen
    name_of = lambda index: term_names[index] if index < len(term_names) else f"Anteil {index + 1}"
    changes = [f'{name_of(index)} {weights_before[index]:.4g}→{weights_after[index]:.4g}' for effect, index in effects[:2] if effect >= 0.05]
    return ", ".join(changes) or "keine nennenswerte Änderung"


def hms_codes(print_state):
    return {f'{hms_entry.get("attr")}:{hms_entry.get("code")}' for hms_entry in print_state.get("hms") or [] if isinstance(hms_entry, dict)}


def track_disturb(printer):
    """Erkennt alles, was eine Schicht laenger macht, ohne dass es am normalen Drucken liegt: Pause, Filament leer,
    Filamentwechsel, Duesenreinigung und andere Zwischenschritte, neue Stoerungsmeldung, Fehlercode, geaenderte
    Tempostufe. Eine so gestoerte Schicht wird nicht gelernt. Aufruf unter lock, bei jeder Meldung des Druckers."""
    print_state = printer["print"]
    cause = None
    gcode_state, stage_number = print_state.get("gcode_state"), details._i(print_state.get("stg_cur"))
    if gcode_state != "RUNNING":
        cause = details.STATE.get(gcode_state, gcode_state or "kein Druck")
    elif stage_number not in (None, 0, -1, 255) and not hold_cause(printer):
        # (Zwischenschritte mitten im Druck sind keine Störung mehr: Ihre Dauer wird gemessen und abgezogen, track_hold)
        cause = details.STAGES.get(stage_number, f"Schritt {stage_number}")
    elif hms_codes(print_state) - printer.get("_hms0", set()):
        cause = "neue Störungsmeldung"
    elif details._i(print_state.get("print_error")) or details._i(print_state.get("mc_print_error_code")):
        cause = "Fehlercode"
    elif printer.get("_lvl0") is not None and print_state.get("spd_lvl") != printer["_lvl0"]:
        cause = "Tempostufe geändert"
    if cause and not printer.get("disturb"):
        printer["disturb"] = cause
        if isinstance(print_state.get("layer_num"), int) and print_state["layer_num"] >= 1:
            log.info("Schicht %s: Abschnitt gestört (%s), wird nicht gelernt", print_state["layer_num"], cause)


def hold_cause(printer):
    """Grund, wenn der Drucker mitten im Druck etwas anderes tut als drucken (Düsen- oder Filamentwechsel,
    Düsenreinigung ...): Der Druckzustand bleibt dabei "RUNNING", nur der Schritt (stg_cur) wechselt. Sonst None."""
    print_state = printer["print"]
    stage_number = details._i(print_state.get("stg_cur"))
    if print_state.get("gcode_state") != "RUNNING" or stage_number in (None, 0, -1, 255) or not (details._i(print_state.get("layer_num")) or 0) >= 1:
        return None
    if stage_number == 4 and len(((print_state.get("device") or {}).get("nozzle") or {}).get("info") or []) > 1:
        return "Düsenwechsel"                   # Drucker mit Düsenmagazin: zum Filament wird die ganze Düse getauscht
    return details.STAGES.get(stage_number, f"Schritt {stage_number}")


def track_hold(printer):
    """Misst, wie lange der Drucker in der laufenden Schicht nicht gedruckt hat (siehe hold_cause). Diese Zeit wird von
    "läuft seit" abgezogen, damit die Anzeige an der Stelle stehen bleibt und danach richtig weiterläuft.
    Aufruf unter lock bei jeder Meldung, vor track_layer (das die Summe beim Schichtwechsel zurücksetzt)."""
    cause, now = hold_cause(printer), time.time()
    if cause and not printer.get("hold_since"):
        printer["hold_since"], printer["hold_cause"] = now, cause
        log.info("Schicht %s: Drucker unterbricht (%s), Anzeige wartet", printer["print"].get("layer_num"), cause)
    elif not cause and printer.get("hold_since"):
        printer["hold_sum"] = printer.get("hold_sum", 0.0) + now - printer["hold_since"]
        if printer.get("times"):
            printer["times"]["hold_s"] = printer["times"].get("hold_s", 0.0) + now - printer["hold_since"]      # Summe über den ganzen Druck
        log.info("Schicht %s: %s beendet nach %.0f s", printer["print"].get("layer_num"), printer.get("hold_cause"), now - printer["hold_since"])
        printer["hold_since"] = printer["hold_cause"] = None


# Was der Server je Schicht aus der Druckdatei behaelt: die Anteile der Zeitrechnung und die Fortschrittsmarken
META_FIELDS = ("Ta", "Tb", "As", "Bd", "P", "Ba", "K", "marks", "Le")


def held(printer):
    """Sekunden, die in der laufenden Schicht nicht gedruckt wurde (abgeschlossene Unterbrechungen plus die laufende)."""
    return printer.get("hold_sum", 0.0) + (time.time() - printer["hold_since"] if printer.get("hold_since") else 0.0)


# Niveau je Druck: Die gelernten Faktoren aendern sich nur langsam (jede neue Messung ist eine von vielen). Damit die
# Schaetzung dem laufenden Druck trotzdem folgt, gibt es zusaetzlich einen Faktor auf die ganze berechnete Zeit: das
# Verhaeltnis "echt gedauert / gerechnet" ueber die juengste Druckzeit. Aeltere Schichten verblassen mit LEVEL_MEMORY
# Sekunden Druckzeit; LEVEL_PRIOR Sekunden wirken wie Messungen mit dem Wert 1, damit die ersten Schichten das Niveau
# nicht herumreissen. Summen ueber aufeinanderfolgende Schichten sind genau bekannt, deshalb ist das Verhaeltnis stabil.
# Nachgespielt am 18.12.2026 an zwei Drucken: Abweichung ueber je 20 Schichten 0,67 -> 0,31 % und 0,82 -> 0,38 %.
LEVEL_MEMORY, LEVEL_PRIOR = 120.0, 30.0


# Erste Schicht getrennt: Sie läuft anders als alle anderen (langsam, kleine Beschleunigung, oft mit Wartezeiten) und
# wird deshalb schlechter getroffen. Früher ging sie wie jede Schicht ins Niveau des Drucks und ins Lernen ein - ihr
# Fehler verschob dann die Schätzung der folgenden Minuten. Nachgerechnet am 19.12.2026 an 7 Drucken: Abweichung in
# den ersten 3 Minuten nach der ersten Schicht 1,20 % -> 1,05 % (vor der Eckenkorrektur der ersten Schicht 1,72 % ->
# 1,05 %). Jetzt hat sie je Druckbedingung einen eigenen Faktor (echt / gerechnet über die bisherigen ersten
# Schichten), zählt nicht fürs Niveau und steht nicht bei den übrigen Messungen.
FIRST_LAYER_PRIOR_S = 60.0       # Sekunden, die wie Messungen mit Faktor 1 wirken


def first_layer_factor_for(key, weights):
    """Faktor auf die berechnete Zeit der ersten Schicht für diese Druckbedingung (1,0 ohne Erfahrung)."""
    rows = (learn["contexts"].get(key) or {}).get("first") or []
    seconds_measured = sum(row["y"] for row in rows)
    seconds_calculated = sum(gcodeview.predict(row["b"], weights) for row in rows)
    return min(1.2, max(0.85, (seconds_measured + FIRST_LAYER_PRIOR_S) / (seconds_calculated + FIRST_LAYER_PRIOR_S)))


def level_of(printer):
    seconds_actual, seconds_predicted = printer.get("lvl") or (0.0, 0.0)
    return min(1.25, max(0.8, (seconds_actual + LEVEL_PRIOR) / (seconds_predicted + LEVEL_PRIOR)))


# Vorlauf der Meldungen (siehe gcodeview.LEAD_CANDIDATES_MM): Der Drucker meldet eine Marke, wenn die Duese noch eine feste
# Wegstrecke davor ist. Wie lang die Strecke ist, lernt der Server je Drucker: Fuer jedes Paar aufeinanderfolgender
# Marken einer Schicht vergleicht er den echten Abstand mit dem gerechneten, fuer jede Strecke aus der Liste, und zaehlt
# den quadrierten Fehler zusammen. Es gilt die Strecke mit der kleinsten Summe. Wo der Druck schnell laeuft, sagen alle
# Strecken fast dasselbe voraus; solche Paare tragen nur Rauschen bei und werden nicht gezaehlt (LEAD_MIN_SPREAD_S).
# Gelernt wird also nur an langsamen Stellen, z. B. in Bruecken.
LEAD_MIN_SPREAD_S = 0.5          # ein Paar zaehlt nur, wenn kuerzeste und laengste Strecke mindestens so weit auseinanderliegen
LEAD_MIN_PAIRS = 100             # so viele solche Paare, bevor vom Startwert abgewichen wird
LEAD_SWITCH_GAIN = 0.95          # umgestellt wird erst, wenn die neue Strecke mindestens 5 % weniger Fehler hat
LEAD_ERROR_CAP_S = 6.0           # ein einzelnes Paar zaehlt hoechstens mit diesem Fehler (Aussetzer der Verbindung)
LEAD_MEMORY_PAIRS = 4000         # darueber werden die Summen halbiert, damit neuere Drucke Gewicht behalten


def lead_entry(serial):
    """Der gelernte Vorlauf dieses Druckers: {"mm": geltende Strecke, "sums": Fehlersumme je Strecke, "n": Markenpaare}."""
    entry = learn["lead"].get(serial)
    if entry is None:
        entry = learn["lead"][serial] = {"mm": gcodeview.LEAD_START_MM, "sums": [0.0] * len(gcodeview.LEAD_CANDIDATES_MM), "n": 0}
    return entry


def lead_index(serial):
    """Stelle der geltenden Strecke in gcodeview.LEAD_CANDIDATES_MM."""
    millimetres = (learn["lead"].get(serial) or {}).get("mm", gcodeview.LEAD_START_MM)
    return gcodeview.LEAD_CANDIDATES_MM.index(millimetres) if millimetres in gcodeview.LEAD_CANDIDATES_MM else gcodeview.LEAD_CANDIDATES_MM.index(gcodeview.LEAD_START_MM)


def lead_scale(layer_meta, weights):
    """Die Vorlaufzeiten stammen aus der Bewegungssimulation; dieser Faktor rechnet sie auf die gelernte Schichtzeit um."""
    simulated = sum(layer_meta.get("Tb") or [])
    return gcodeview.layer_time(layer_meta, "b", weights) / simulated if simulated > 0 else 1.0


def learn_lead(serial, printer, model, earlier, later):
    """Ein Paar aufeinanderfolgender Marken derselben Schicht auswerten (siehe oben)."""
    if earlier["layer"] != later["layer"] or earlier["held"] != later["held"] or not earlier.get("lead") or not later.get("lead"):
        return
    real = later["t"] - earlier["t"]
    if not 1.5 <= real <= 90.0:
        return
    weights = (printer.get("w") or gcodeview.DEFAULTS)["b"]
    if len(later["shares"]) != len(weights) or len(earlier["shares"]) != len(weights):
        return
    speed = time_scale(printer)
    scale = lead_scale(model["meta"][later["layer"] - 1], weights)
    calculated = (gcodeview.predict(later["shares"], weights) - gcodeview.predict(earlier["shares"], weights)) * level_of(printer) / speed
    shifts = [(later["lead"][candidate] - earlier["lead"][candidate]) * scale / speed for candidate in range(len(gcodeview.LEAD_CANDIDATES_MM))]
    if max(shifts) - min(shifts) < LEAD_MIN_SPREAD_S:
        return
    entry = lead_entry(serial)
    for candidate, shift in enumerate(shifts):
        error = real - (calculated - shift)
        entry["sums"][candidate] += min(abs(error), LEAD_ERROR_CAP_S) ** 2
    entry["n"] += 1
    if entry["n"] > LEAD_MEMORY_PAIRS:
        entry["sums"] = [value / 2 for value in entry["sums"]]; entry["n"] //= 2
    current = lead_index(serial)
    best = min(range(len(entry["sums"])), key=entry["sums"].__getitem__)
    # Behutsam nachstellen: je Druck hoechstens einmal und nur um einen Schritt in Richtung der besten Strecke. Die
    # Aufzeichnungen verschiedener Teile zogen den Wert sonst hin und her (Mehrfarb-Drucke mit schnellen Bruecken Richtung
    # 0 mm, langsame Bruecken Richtung 45 mm) - die reine Wegstrecke beschreibt den Vorlauf offenbar nicht vollstaendig.
    job = printer.get("model_key")
    if (entry["n"] >= LEAD_MIN_PAIRS and best != current and entry["sums"][best] <= entry["sums"][current] * LEAD_SWITCH_GAIN
            and (job is None or entry.get("job") != job)):
        step = current + (1 if best > current else -1)
        log.info("Vorlauf der Meldungen: %d mm statt %d mm (aus %d Markenpaaren; am besten passen derzeit %d mm mit %.2f s mittlerem Fehler, bisher %.2f s)",
                 gcodeview.LEAD_CANDIDATES_MM[step], gcodeview.LEAD_CANDIDATES_MM[current], entry["n"], gcodeview.LEAD_CANDIDATES_MM[best],
                 (entry["sums"][best] / entry["n"]) ** 0.5, (entry["sums"][current] / entry["n"]) ** 0.5)
        entry["mm"] = gcodeview.LEAD_CANDIDATES_MM[step]; entry["job"] = job
    learn["dirty"] = True


def track_mark(serial, printer):
    """Fortschrittsmarken: Der Slicer schreibt etwa alle 20 bis 60 Sekunden Druckzeit "M73 P<Prozent> R<Restminuten>" in
    den G-Code, und der Drucker meldet den neuen Wert, sobald er die Zeile einliest - die Duese ist dann noch um den
    Vorlauf davor (siehe oben). Aendert sich Prozent oder Restzeit, steht damit fest, wo der Drucker in der Schicht ist.
    Die Seite richtet die Animation daran aus (public_mark), statt eine ganze Schicht lang nur zu rechnen.
    Aufruf unter lock, nach track_layer."""
    report = printer["print"]
    values, previous = (report.get("mc_percent"), report.get("mc_remaining_time")), printer.get("mark_seen")
    if values == previous:
        return
    printer["mark_seen"] = values
    model, layer_number = printer.get("gmodel"), report.get("layer_num")
    # Der Beginn der Schicht muss dafuer nicht bekannt sein: Nach einem Einstieg mitten in der Schicht (z. B. Neustart des
    # Servers waehrend des Drucks) ist die erste Marke der frueheste Punkt, an dem die Position wieder feststeht.
    if (previous is None or report.get("gcode_state") != "RUNNING" or not model
            or not isinstance(layer_number, int) or not 1 <= layer_number <= len(model["meta"])):
        return
    # Die Marke, an der genau dieser Wert zum ersten Mal steht. Steht sie nicht in der gemeldeten Schicht (der Wechsel
    # lag z. B. am Ende der Schicht davor), wird nichts gesetzt.
    last_percent = last_remaining = None
    if layer_number >= 2 and model["meta"][layer_number - 2].get("marks"):
        last_percent, last_remaining = model["meta"][layer_number - 2]["marks"][-1][:2]
    for entry in model["meta"][layer_number - 1].get("marks") or []:
        percent, remaining, shares = entry[:3]
        percent_reached = values[0] != previous[0] and percent == values[0] and percent != last_percent
        remaining_reached = values[1] != previous[1] and remaining == values[1] and remaining != last_remaining
        if percent_reached or remaining_reached:
            earlier = printer.get("mark")
            printer["mark"] = {"layer": layer_number, "shares": shares, "lead": entry[3] if len(entry) > 3 else None,
                               "t": time.time(), "held": held(printer), "undisturbed": not printer.get("disturb")}
            if earlier and earlier.get("undisturbed") and printer["mark"]["undisturbed"]:
                learn_lead(serial, printer, model, earlier, printer["mark"])
            # die Marke ist ein Messpunkt: Abschnitt seit dem vorigen Punkt messen, der naechste beginnt hier
            lead = lead_seconds(serial, printer, model["meta"][layer_number - 1], printer["mark"]["lead"])
            point_id = ["P", percent] if percent_reached else ["R", remaining]
            if measure_segment(serial, printer, layer_number, shares, lead, point_id, False) != "kurz":
                set_point(printer, layer_number, shares, lead, point_id)
            return
        last_percent, last_remaining = percent, remaining


def public_mark(serial, printer):
    """Die zuletzt erreichte Fortschrittsmarke der laufenden Schicht fuer die Seite: wie weit die Schicht in dem Moment war,
    in dem die Meldung kam (Anteil der gerechneten Schichtzeit mit den aktuellen Gewichten, um den Vorlauf zurueckversetzt),
    und wie viele Sekunden reine Druckzeit seitdem vergangen sind. None, wenn in dieser Schicht noch keine Marke
    erreicht wurde."""
    mark, model = printer.get("mark"), printer.get("gmodel")
    if not mark or not model or mark["layer"] != printer["print"].get("layer_num") or not 1 <= mark["layer"] <= len(model["meta"]):
        return None
    weights = (printer.get("w") or gcodeview.DEFAULTS)["b"]
    if len(mark["shares"]) != len(weights):
        return None
    layer_meta = model["meta"][mark["layer"] - 1]
    layer_seconds = gcodeview.layer_time(layer_meta, "b", weights)
    if layer_seconds <= 0:
        return None
    lead_seconds = mark["lead"][lead_index(serial)] * lead_scale(layer_meta, weights) if mark.get("lead") else 0.0
    seconds_since = time.time() - mark["t"] - max(0.0, held(printer) - mark["held"])
    return {"layer": mark["layer"], "fraction": round(max(0.0, min(1.0, (gcodeview.predict(mark["shares"], weights) - lead_seconds) / layer_seconds)), 5),
            "age_s": round(max(0.0, seconds_since), 1)}


def layer_start_lead(serial, printer):
    """So viele Sekunden nach der Meldung des Schichtwechsels beginnt die Schicht wirklich: Die Duese faehrt bei der
    Meldung noch den Rest der vorigen Schicht (Vorlauf am Schichtende, siehe gcodeview.LEAD_CANDIDATES_MM)."""
    model, layer_number = printer.get("gmodel"), printer["print"].get("layer_num")
    if not model or not isinstance(layer_number, int) or not 2 <= layer_number <= len(model["meta"]) + 1:
        return 0.0
    previous_meta = model["meta"][layer_number - 2]
    if not previous_meta.get("Le"):
        return 0.0
    weights = (printer.get("w") or gcodeview.DEFAULTS)["b"]
    speed = time_scale(printer)
    return previous_meta["Le"][lead_index(serial)] * lead_scale(previous_meta, weights) / speed


# ---------------------------------------------------------------------------------------------------------------------
# Messen in Abschnitten. Ein Messpunkt ist jede Meldung, mit der der Drucker sagt, wo er ist: eine Fortschrittsmarke oder
# ein Schichtwechsel - jeweils um den Vorlauf zurueckversetzt (siehe gcodeview.LEAD_CANDIDATES_MM). Zwischen zwei
# Messpunkten liegt ein Abschnitt mit echter und gerechneter Dauer. Alles Weitere arbeitet nur mit Abschnitten:
#   - das Lernen der Faktoren (ein Abschnitt = eine Messung im Lerngedaechtnis),
#   - das Niveau des laufenden Drucks (level_of),
#   - der Verlauf in der Pruefansicht der Seite.
# Bis zum 20.12.2026 wurde je Schicht gemessen. Nachgerechnet an 15 Drucken, getestet jeweils an einem Teil, das nicht
# mitgelernt wurde: Abweichungen ueber 3 s an den Marken 62 -> 35, Fehler der Schichtdauer 3,62 % -> 2,66 %.
# Die Faktoren selbst kommen aus Abschnitten und aus Schichten fast gleich heraus.
SEGMENT_MIN_S = 3.0              # kuerzere Abschnitte werden nicht einzeln gemessen: der Drucker meldet nur etwa jede Sekunde
REFIT_EVERY = 4                  # nach so vielen neuen Messungen werden die Faktoren neu angepasst (und an jedem Schichtende)
FIRST_LAYER_KEEP_SEGMENTS = 300  # so viele Abschnitte erster Schichten merken (eigener Faktor, siehe first_layer_factor_for)


def lead_seconds(serial, printer, layer_meta, lead_times):
    """Vorlauf eines Messpunkts in Sekunden: so lange nach der Meldung ist die Duese wirklich dort."""
    if not lead_times:
        return 0.0
    weights = (printer.get("w") or gcodeview.DEFAULTS)["b"]
    speed = time_scale(printer)
    return lead_times[lead_index(serial)] * lead_scale(layer_meta, weights) / speed


def archive_segment(printer, record):
    """Zeitleiste der Abschnitte fuers Nachrechnen und fuer den Neuaufbau des Lerngedaechtnisses (segments.jsonl)."""
    archive_dir = printer.get("archive")
    if not archive_dir:
        return
    try:
        with open(os.path.join(archive_dir, "segments.jsonl"), "a", encoding="utf-8") as file:
            file.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as error:
        log.warning("Archiv: Abschnitt nicht speicherbar: %s", error)


# ---- Tempostufen (Leise, Standard, Sport, Ludicrous; siehe gcodeview.SPEED_LEVELS)
# Die Zeiten je Schicht (model["meta"]) werden beim Laden fuer Standard gerechnet. Laeuft der Drucker auf einer anderen
# Stufe, werden sie mit deren Vorschub und Beschleunigung neu gerechnet (level_meta) und treten an die Stelle der
# Standard-Zeiten (level_apply); model["meta_level"] sagt, fuer welche Stufe model["meta"] gerade gilt. Solange die
# Rechnung fuer eine Stufe noch nicht fertig ist - einige Sekunden nach dem Umschalten -, gelten die vorhandenen Zeiten,
# pauschal mit den angezeigten Prozentzahlen umgerechnet (time_scale).
def time_scale(printer):
    """Faktor, durch den die gerechneten Zeiten zu teilen sind: 1, wenn sie schon fuer die laufende Tempostufe gerechnet
    sind; sonst das Verhaeltnis der angezeigten Prozentzahlen (die pauschale Umrechnung)."""
    shown = (printer["print"].get("spd_mag") or 100) / 100
    meta_level = (printer.get("gmodel") or {}).get("meta_level", 2)
    return shown / gcodeview.SPEED_LEVELS[meta_level]["anzeige"]


def level_wanted(printer):
    """Tempostufe, fuer die die Zeiten gerechnet sein sollten, falls das nicht die ist, fuer die sie gerade gelten; sonst
    None. Unbekannte Stufen und Drucke mit abgewaehlten Bauteilen (deren Zeiten sind fuer Standard zusammengesetzt)
    bleiben bei Standard mit pauschaler Umrechnung."""
    model = printer.get("gmodel")
    if not model:
        return None
    level = details._i(printer["print"].get("spd_lvl")) or 2
    if level not in gcodeview.SPEED_LEVELS or printer.get("skipped"):
        level = 2
    return None if model.get("meta_level", 2) == level else level


def level_meta(gcode_text, level):
    """Zeiten je Schicht fuer eine Tempostufe: der G-Code noch einmal durchgerechnet, mit Vorschub und Beschleunigung
    dieser Stufe. Liegt neben den Modellen im Zwischenspeicher."""
    cache_path = None
    if PARSER_STAMP:
        cache_path = os.path.join(MODEL_CACHE_DIR, f'{hashlib.sha1(gcode_text.encode("utf-8", "replace")).hexdigest()}-{PARSER_STAMP}-stufe{level}.json.gz')
        try:
            with open(cache_path, "rb") as cache_file:
                meta = json.loads(gzip.decompress(cache_file.read()))
            os.utime(cache_path)
            return meta
        except (OSError, ValueError, EOFError):
            pass
    factors = gcodeview.SPEED_LEVELS[level]
    model = gcodeview.parse_gcode(gcode_text, with_marks=True, feed_factor=factors["vorschub"], accel_factor=factors["beschleunigung"])
    meta = [{field: layer[field] for field in META_FIELDS if field in layer} for layer in model["layers"]]
    if cache_path:
        try:
            os.makedirs(MODEL_CACHE_DIR, exist_ok=True)
            with open(cache_path + ".teil", "wb") as cache_file:
                cache_file.write(gzip.compress(json.dumps(meta, separators=(",", ":")).encode(), 5))
            os.replace(cache_path + ".teil", cache_path)
        except OSError as error:
            log.warning("Zwischenspeicher für Druckdateien nicht beschreibbar: %s", error)
    return meta


def level_apply(printer, level, meta):
    """Die Zeiten einer Tempostufe in Kraft setzen (unter lock). Der Abschnitt, in dem das geschieht, zaehlt als gestoert:
    Sein Anfang ist noch mit den alten Zeiten gerechnet."""
    model = printer["gmodel"]
    levels = model.setdefault("levels", {})
    if model.get("meta_level", 2) not in levels:
        levels[model.get("meta_level", 2)] = model["meta"]
    levels[level] = meta
    if len(meta) != len(model["meta"]):
        return False
    model["meta"], model["meta_level"] = meta, level
    printer["disturb"] = printer.get("disturb") or "Zeiten der Tempostufe neu gerechnet"
    return True


def level_switch(serial, key):
    """Aus model_loop: Laeuft der Drucker auf einer Stufe, fuer die die Zeiten noch nicht gelten, werden sie gerechnet
    (ausserhalb von lock, das dauert einige Sekunden) und in Kraft gesetzt."""
    with lock:
        printer = printers[serial]
        if printer.get("model_key") != key:
            return
        level = level_wanted(printer)
        if level is None:
            return
        meta, gcode_text = (printer["gmodel"].get("levels") or {}).get(level), printer.get("gtext")
    if meta is None:
        if not gcode_text:
            return
        try:
            meta = level_meta(gcode_text, level)
        except Exception:
            log.exception("Zeiten für Tempostufe %s nicht berechenbar", level)
            return
    with lock:
        printer = printers[serial]
        if printer.get("model_key") == key and level_wanted(printer) == level and level_apply(printer, level, meta):
            log.info("Tempostufe %s: Zeiten mit Vorschub x%s und Beschleunigung x%s gerechnet", details.SPEED.get(level, level),
                     gcodeview.SPEED_LEVELS[level]["vorschub"], gcodeview.SPEED_LEVELS[level]["beschleunigung"])


# ---- Uhr der Animation (siehe uhr.py): Der Server fuehrt je Drucker eine Uhr, die sagt, wo der Druck gerade steht.
# Sie wird bei jeder Meldung des Druckers nachgefuehrt und laeuft dazwischen nach der gerechneten Zeit weiter. Die Seite
# bekommt ihren Stand mit dem Zustand und zaehlt nur von Bild zu Bild weiter.
def clock_durations(serial, printer):
    """Gerechnete Dauer jeder Schicht bei 100 % Tempo mit den gelernten Gewichten, dem Niveau dieses Drucks und dem eigenen
    Faktor der ersten Schicht - dieselben Zahlen, mit denen die Seite die Bahnpunkte verteilt. Dazu ein Schluessel, der
    sich aendert, wenn sie sich aendern."""
    model = printer.get("gmodel")
    if not model:
        return None, None
    weights = (printer.get("w") or gcodeview.DEFAULTS)["b"]
    level = round(level_of(printer), 3)
    first_layer_factor = round(first_layer_factor_for(context_of(serial, printer)[0], weights), 4)
    key = (printer.get("model_key"), model.get("meta_level", 2), tuple(weights), level, first_layer_factor)
    cached = printer.get("clock_durations")
    if not cached or cached[0] != key:
        scaled = [weight * level for weight in weights]
        durations = [gcodeview.layer_time(layer_meta, "b", scaled) * (first_layer_factor if number == 0 else 1.0) for number, layer_meta in enumerate(model["meta"])]
        cached = printer["clock_durations"] = (key, durations)
    return cached[1], key


def layer_estimate(serial, printer):
    """Gerechnete Dauer der laufenden Schicht in echten Sekunden, oder None."""
    durations, _ = clock_durations(serial, printer)
    layer_number = printer["print"].get("layer_num")
    if not durations or not isinstance(layer_number, int) or not 1 <= layer_number <= len(durations):
        return None
    return round(durations[layer_number - 1] / time_scale(printer), 1)


def clock_report(serial, printer):
    """Was der Drucker zuletzt gemeldet hat, in der Form, die die Uhr braucht."""
    print_state = printer["print"]
    # Nicht bei null abschneiden: Der Drucker meldet den Schichtwechsel, waehrend die Duese noch den Vorlauf der vorigen
    # Schicht faehrt. In dieser Zeit ist der Wert negativ, der Sollwert der Uhr liegt dann richtig im Ende der vorigen
    # Schicht. Abgeschnitten bekam die Uhr bei jedem Schichtwechsel einen um den Vorlauf zu weit vorn liegenden Sollwert,
    # hielt sich fuer zurueck, holte auf und liess sich wieder fallen (21.12.2026: im Mittel -0,7 s je Schichtwechsel).
    elapsed = time.time() - printer["layer_start"] - held(printer) - layer_start_lead(serial, printer) if printer.get("layer_start") else None
    return {"state": print_state.get("gcode_state"), "layer": print_state.get("layer_num") or 0, "elapsed": elapsed, "speed": 100 * time_scale(printer),
            "hold": printer.get("hold_cause") if printer.get("hold_since") else None, "mark": public_mark(serial, printer)}


def track_clock(serial, printer):
    """Uhr mit der juengsten Meldung nachfuehren. Jeder neue Messpunkt kommt ins Archiv (uhr.jsonl), damit sich spaeter
    nachvollziehen laesst, wie weit die Uhr dort danebenlag und was sie daraus gemacht hat."""
    durations, key = clock_durations(serial, printer)
    printer["clock"], measured = uhr.sync(printer.get("clock"), time.time(), clock_report(serial, printer), durations, key)
    if measured and printer.get("archive"):
        try:
            with open(os.path.join(printer["archive"], "uhr.jsonl"), "a", encoding="utf-8") as file:
                file.write(json.dumps(dict(measured, t=round(time.time(), 2)), ensure_ascii=False) + "\n")
        except OSError as error:
            log.warning("Archiv: Messpunkt der Uhr nicht speicherbar: %s", error)
    return measured


def set_point(printer, layer_number, shares, lead, point_id):
    """Den Messpunkt merken, an dem der naechste Abschnitt beginnt. Stoerungen zaehlen ab hier neu (fuer die Zeitleiste
    der Schichten bleibt in disturb_layer stehen, was in dieser Schicht schon war)."""
    printer["point"] = {"t": time.time(), "layer": layer_number, "shares": list(shares), "lead": lead, "held": held(printer), "id": point_id}
    printer["disturb_layer"] = printer.get("disturb_layer") or printer.get("disturb")
    printer["disturb"] = None
    printer["_hms0"] = hms_codes(printer["print"]); printer["_lvl0"] = printer["print"].get("spd_lvl")
    track_disturb(printer)                       # falls die Stoerung ueber den Messpunkt hinweg anhaelt


def measure_segment(serial, printer, layer_number, shares, lead, point_id, is_layer_end):
    """Der Drucker hat einen Messpunkt gemeldet: den Abschnitt seit dem vorigen Messpunkt messen, daraus lernen und das
    Niveau nachfuehren. shares: Anteile der Rechnung vom Beginn der Schicht bis zu diesem Punkt, lead: sein Vorlauf in
    Sekunden. -> True (gemessen), "kurz" (zu kurz, der Abschnitt laeuft bis zum naechsten Punkt weiter) oder False
    (kein Anfangspunkt). Aufruf unter lock."""
    begin, model, now = printer.get("point"), printer.get("gmodel"), time.time()
    if not begin or not model or begin["layer"] != layer_number or len(begin["shares"]) != len(shares):
        return False
    speed = time_scale(printer)
    # Reine Druckzeit: ohne die Zeit, in der der Drucker in diesem Abschnitt z. B. die Duese gewechselt hat.
    held_seconds = max(0.0, held(printer) - begin["held"])
    hold_spans_point = bool(printer.get("hold_since")) and printer["hold_since"] < now - 0.5       # Wechsel laeuft ueber den Messpunkt
    actual = (now + lead) - (begin["t"] + begin["lead"]) - held_seconds
    if actual < SEGMENT_MIN_S and not hold_spans_point:
        return "kurz"
    actual = max(0.1, actual)
    features = [max(0.0, value - begun) if index < gcodeview.NK else value - begun for index, (value, begun) in enumerate(zip(shares, begin["shares"]))]
    seconds_at_full_speed = actual * speed                      # auf 100 % Tempo umgerechnet
    key, label = context_of(serial, printer)
    weights = printer.setdefault("w", {weight_mode: list(default_weights) for weight_mode, default_weights in gcodeview.DEFAULTS.items()})
    level_before = level_of(printer)
    predicted_without_level = gcodeview.predict(features, weights["b"])      # gerechnete Zeit mit den Faktoren, ohne Niveau
    is_first_layer = layer_number == 1                                         # die erste Schicht wird getrennt behandelt
    first_layer_factor = first_layer_factor_for(key, weights["b"]) if is_first_layer else 1.0
    printer["segment_index"] = printer.get("segment_index", 0) + 1
    entry = {"n": layer_number, "seg": printer["segment_index"], "end": is_layer_end, "actual": round(actual, 1), "speed": speed, "lv0": round(level_before, 4),
             "fb": [round(value, 3) for value in features], "wb0": list(weights["b"]),
             "pb": round(predicted_without_level * level_before * first_layer_factor / speed, 2),          # so wurde geschaetzt
             "db": round(gcodeview.predict(features, gcodeview.DEFAULTS["b"]) / speed, 2)}                 # mit Werkswerten
    if is_first_layer:
        entry["first_layer_factor"] = round(first_layer_factor, 4)
    ratio = seconds_at_full_speed / max(gcodeview.predict(features, gcodeview.DEFAULTS["b"]), 0.01)
    speed_level = printer["print"].get("spd_lvl")
    why = ""
    if hold_spans_point:
        why = f'{printer.get("hold_cause") or "Unterbrechung"} lief über den Messpunkt, nicht eingerechnet'
    elif printer.get("disturb") or printer.get("skip_busy"):
        why = f'Unterbrechung in diesem Abschnitt ({printer.get("disturb") or "Bauteil übersprungen"}), nicht eingerechnet'
    elif printer["print"].get("gcode_state") != "RUNNING" or (actual >= 5 and not 0.4 <= ratio <= 2.5):
        why = "Ausreißer (z. B. Pause), nicht eingerechnet"
    disturbance = why
    if not disturbance and is_first_layer:
        # Erste Schicht: eigener Faktor, kein Niveau (siehe first_layer_factor_for)
        context = learn["contexts"].setdefault(key, {"label": label, "obs": []})
        context["label"] = label
        context.setdefault("first", []).append({"t": int(now), "job": printer.get("model_key"), "y": round(seconds_at_full_speed, 2), "b": entry["fb"]})
        del context["first"][:-FIRST_LAYER_KEEP_SEGMENTS]
        learn["dirty"] = True
        why = f'erste Schicht: wird getrennt gelernt (eigener Faktor jetzt {first_layer_factor_for(key, weights["b"]):.3f})'.replace(".", ",")
    elif not disturbance:
        # Niveau nachfuehren: aeltere Abschnitte verblassen, dieser kommt dazu
        seconds_actual, seconds_predicted = printer.get("lvl") or (0.0, 0.0)
        fade = math.exp(-seconds_at_full_speed / LEVEL_MEMORY)
        printer["lvl"] = (seconds_actual * fade + seconds_at_full_speed, seconds_predicted * fade + predicted_without_level)
        context = learn["contexts"].setdefault(key, {"label": label, "obs": []})
        context["label"] = label
        context["obs"].append({"t": int(now), "job": printer.get("model_key"), "n": layer_number, "y": round(seconds_at_full_speed, 2), "b": entry["fb"]})
        del context["obs"][:-MAX_OBS]
        learn["dirty"] = True
        printer["refit_due"] = printer.get("refit_due", 0) + 1
    if printer.get("refit_due", 0) >= REFIT_EVERY or (is_layer_end and printer.get("refit_due")):
        weights["b"] = gcodeview.fit(context_rows(key, "b"), "b")
        printer["refit_due"] = 0
        entry["fit"] = True
    entry["wb1"] = list(weights["b"])
    entry["lv1"] = round(level_of(printer), 4)
    entry["why"] = why; entry["used"] = len((learn["contexts"].get(key) or {}).get("obs", []))
    if held_seconds:
        entry["held"] = round(held_seconds, 1)
    archive_segment(printer, {"n": layer_number, "from": begin["id"], "to": point_id, "t": int(now), "actual": round(actual, 2), "speed": speed,
                              "lvl": speed_level, "why": disturbance, **({"held": round(held_seconds, 1)} if held_seconds else {})})
    printer["last_layer"] = entry
    printer.setdefault("history", []).append(entry)
    del printer["history"][:-400]
    if entry.get("fit") or disturbance:
        log.info("Schicht %d, Abschnitt %d: echt %.1f s | gerechnet %.1f s (%+.1f %%) | %s", layer_number, entry["seg"], actual, entry["pb"],
                 (entry["pb"] - actual) / actual * 100,
                 disturbance or ("%d Messungen im Gedächtnis; %s" % (entry["used"], describe_change("b", entry["wb0"], entry["wb1"], features, speed))))
    return True


def track_layer(serial, printer):
    """Schichtwechsel: Das Ende der alten Schicht ist ein Messpunkt (measure_segment), der Beginn der neuen der naechste.
    Dazu die Zeitleiste der Schichten fuers Archiv. Aufruf unter lock."""
    layer_number, previous_layer = printer["print"].get("layer_num"), printer.get("layer_seen")
    if layer_number == previous_layer:
        return
    now = time.time()
    model = printer.get("gmodel")
    lead_at_change = 0.0
    # Der Drucker meldet etwa einmal je Sekunde. Dauert eine Schicht kürzer (z. B. bei Teilen mit versetzten Schichthöhen,
    # wo jede zweite Schicht nur ein paar Bahnen hat), sieht man ihre Nummer nie: Die Meldung springt von 3 auf 5.
    # Dann sind die Schichten previous_layer bis layer_number-1 zusammen fertig geworden und werden zusammen gemessen.
    if isinstance(layer_number, int) and isinstance(previous_layer, int) and previous_layer < layer_number <= previous_layer + 6:
        layer_started_at = printer.get("layer_start")
        last_finished_layer = layer_number - 1
        if model and 1 <= previous_layer and last_finished_layer <= len(model["meta"]):
            finished = model["meta"][previous_layer - 1:last_finished_layer]
            end_shares = [sum(column) for column in zip(*(gcodeview.features(layer_meta, "b") for layer_meta in finished))]
            lead_at_change = lead_seconds(serial, printer, finished[-1], finished[-1].get("Le"))
            measure_segment(serial, printer, previous_layer, end_shares, lead_at_change, ["E", last_finished_layer], True)
            if layer_started_at:
                speed = time_scale(printer)
                held_seconds = printer.get("hold_sum", 0.0)
                actual = max(0.1, now - layer_started_at - held_seconds)
                disturbance = printer.get("disturb_layer") or printer.get("disturb") or ("Bauteil übersprungen" if printer.get("skip_busy") else "")
                if not disturbance and printer["print"].get("gcode_state") != "RUNNING":
                    disturbance = "Ausreißer (z. B. Pause)"
                # Zeitleiste fuers Nachrechnen: jede Schicht, auch gestoerte (mit Grund)
                archive_layer(printer, {"n": previous_layer, "t": int(now), "actual": round(actual, 2), "speed": speed,
                                        "lvl": printer["print"].get("spd_lvl"), "why": disturbance, **({"held": round(held_seconds, 1)} if held_seconds else {}),
                                        **({"n2": last_finished_layer} if last_finished_layer > previous_layer else {})})
        printer["layer_start"] = now
    else:
        printer["layer_start"] = None            # mitten in einer Schicht eingestiegen: Beginn unbekannt
        printer["point"] = None
    printer["layer_seen"] = layer_number
    # neue Schicht: Unterbrechungszeit zählt neu (eine noch laufende Unterbrechung zählt ab jetzt für die neue Schicht)
    printer["hold_sum"] = 0.0
    if printer.get("hold_since"):
        printer["hold_since"] = now
    printer["disturb_layer"] = None; printer["disturb"] = None
    printer["segment_index"] = 0
    if printer["layer_start"] and model and isinstance(layer_number, int) and 1 <= layer_number <= len(model["meta"]):
        # der Beginn der neuen Schicht ist der naechste Messpunkt (set_point setzt auch die Stoerungsmerker neu)
        set_point(printer, layer_number, [0.0] * len(gcodeview.DEFAULTS["b"]), lead_at_change, ["L", layer_number])
        printer["disturb_layer"] = None
    else:
        printer["point"] = None
        printer["_hms0"] = hms_codes(printer["print"]); printer["_lvl0"] = printer["print"].get("spd_lvl")
        track_disturb(printer)                   # falls die Stoerung ueber den Schichtwechsel hinweg anhaelt


# ---------------------------------------------------------------------------------------------------------------------
# Zeiten des ganzen Drucks: echte vergangene Zeit, eigene Restzeit und am Ende der Vergleich mit der Vorhersage.
#   Druckzeit   = vom Beginn der ersten Schicht bis zur Meldung "fertig" (ohne Aufheizen und Einmessen davor). Nur dafuer
#                 gibt es eine eigene Rechnung; der Slicer nennt denselben Abschnitt "model printing time".
#   Vorhersage  = Summe der berechneten Schichtzeiten mit den gelernten Faktoren, dazu je Filamentwechsel die mittlere
#                 gemessene Unterbrechung (Duesen- oder Filamentwechsel dauern am H3C etwa eine Minute und stehen nicht
#                 in der Bewegungsrechnung). Sie wird einmal zu Beginn der ersten Schicht festgehalten und danach nicht
#                 mehr veraendert, damit der Vergleich am Ende ehrlich ist.
#   Restzeit    = dieselbe Rechnung fuer die restlichen Schichten, mal dem Niveau des laufenden Drucks.
# Der Stand steht zusaetzlich in zeiten.json im Archivordner des Drucks: So uebersteht er einen Neustart des Servers,
# und die Ergebnisse aller Drucke lassen sich spaeter auswerten.
ACTIVE_STATES = ("PREPARE", "RUNNING", "PAUSE", "SLICING")
TIMES_FILE_NAME = "zeiten.json"
TIMES_STORED_FIELDS = ("key", "job", "job_started", "printing_started", "exact", "forecast_own_s", "forecast_changes_s", "forecast_layer",
                       "slicer_s", "printer_remaining_min", "hold_s", "finished", "aborted", "real_s")


def filament_changes_per_layer(model):
    """Je Schicht die Zahl der Filamentwechsel (Wechsel der Filamentnummer von einer Bahn zur naechsten)."""
    changes, previous_filament = [], None
    for layer in model["layers"]:
        count = 0
        for filament in layer.get("pf") or []:
            if previous_filament is not None and filament != previous_filament:
                count += 1
            previous_filament = filament
        changes.append(count)
    return changes


def seconds_per_change(printer, layer_number):
    """Erwartete Unterbrechung je Filamentwechsel: Mittel aus diesem Druck (soweit lueckenlos miterlebt), gestuetzt auf
    das Mittel frueherer Drucke. 0, solange noch nie ein Wechsel gemessen wurde."""
    known = learn.get("changes") or {}
    earlier_mean = known["seconds"] / known["count"] if known.get("count") else None
    times, changes = printer.get("times") or {}, (printer.get("gmodel") or {}).get("changes") or []
    changes_done = sum(changes[:max(layer_number - 1, 0)])          # Wechsel in den abgeschlossenen Schichten
    if times.get("exact") and changes_done >= 1:
        if earlier_mean is None:
            return times.get("hold_s", 0.0) / changes_done
        return (times.get("hold_s", 0.0) + 2 * earlier_mean) / (changes_done + 2)      # frueheres Mittel zaehlt wie zwei Wechsel
    return earlier_mean or 0.0


def own_print_seconds(serial, printer, layer_number, layer_elapsed, with_level):
    """Eigene Rechnung der Druckzeit ab Schicht layer_number (1 = ganzer Druck), in echten Sekunden beim jetzigen Tempo.
    layer_elapsed: so lange laeuft die Schicht layer_number schon (reine Druckzeit). Ergebnis: (Sekunden, davon Wechsel)
    oder None ohne Druckdatei. Aufruf unter lock."""
    model = printer.get("gmodel")
    if not model or not model.get("meta"):
        return None
    weights = (printer.get("w") or gcodeview.DEFAULTS)["b"]
    speed = time_scale(printer)
    level = level_of(printer) if with_level else 1.0
    first_layer_factor = first_layer_factor_for(context_of(serial, printer)[0], weights)
    layer_number = max(layer_number, 1)
    seconds = 0.0
    for number in range(layer_number, len(model["meta"]) + 1):
        layer_seconds = gcodeview.layer_time(model["meta"][number - 1], "b", weights) * (first_layer_factor if number == 1 else level) / speed
        seconds += max(0.0, layer_seconds - layer_elapsed) if number == layer_number else layer_seconds
    changes = model.get("changes") or []
    # Wechsel der laufenden Schicht zaehlen nur, wenn sie gerade erst beginnt (sonst sind sie meist schon vorbei)
    changes_ahead = sum(changes[layer_number:]) + (changes[layer_number - 1] if layer_elapsed <= 1.0 and layer_number <= len(changes) else 0)
    change_seconds = changes_ahead * seconds_per_change(printer, layer_number)
    return seconds + change_seconds, change_seconds


def save_times(printer):
    """Schreibt den Zeitenstand in den Archivordner des Drucks (falls es einen gibt). Aufruf unter lock."""
    times, archive_dir = printer.get("times"), printer.get("archive")
    if not times or not archive_dir or printer.get("model_key") != times.get("key"):
        return
    try:
        temp_path = os.path.join(archive_dir, TIMES_FILE_NAME + ".tmp")
        with open(temp_path, "w", encoding="utf-8") as file:
            json.dump({field: times.get(field) for field in TIMES_STORED_FIELDS}, file, ensure_ascii=False, indent=1)
        os.replace(temp_path, os.path.join(archive_dir, TIMES_FILE_NAME))
    except OSError as error:
        log.warning("Zeiten des Drucks konnten nicht gespeichert werden: %s", error)


def duration_text(seconds):
    seconds = int(round(seconds))
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d} h" if seconds >= 3600 else f"{seconds // 60}:{seconds % 60:02d} min"


def preparation_from_archive():
    """Einmalig, solange noch nichts gelernt ist: die Schritte der Vorbereitung aus den aufgezeichneten Drucken lesen,
    damit die Schaetzung nicht bei null beginnt. Laeuft in einem eigenen Thread, weil es die Aufzeichnungen ganz liest."""
    with lock:
        if learn.get("preparation"):
            return
    collected, count = {}, 0
    try:
        folders = sorted(os.listdir(ARCHIVE_DIR))
    except OSError:
        return
    for folder in folders:
        folder_path = os.path.join(ARCHIVE_DIR, folder)
        try:
            with open(os.path.join(folder_path, "meta.json"), encoding="utf-8") as file:
                serial = json.load(file).get("printer")
            steps = vorbereitung.from_recording(os.path.join(folder_path, "messages.jsonl.gz"))
            if not serial or not steps:
                continue
            with gzip.open(os.path.join(folder_path, "plate.gcode.gz"), "rt", encoding="utf-8", errors="replace") as file:
                nozzle_count = vorbereitung.nozzle_count(file.read(60000))
        except Exception:               # unvollstaendiger Ordner, kaputte Aufzeichnung: ueberspringen
            continue
        vorbereitung.add(collected.setdefault(serial, {}), steps, nozzle_count); count += 1
        time.sleep(0.05)                # den Meldungen der Drucker nicht die Rechenzeit nehmen
    with lock:
        if collected and not learn.get("preparation"):
            learn["preparation"], learn["dirty"] = collected, True
    log.info("Vorbereitung: Schritte aus %d aufgezeichneten Drucken gelernt", count)


def preparation_learned(serial, printer, now):
    """Rest der Vorbereitung in Sekunden aus den gelernten Dauern der Schritte, die der Drucker angekuendigt hat, und die
    Schritte, fuer die es noch keine Messung gibt. (None, []) wenn der Drucker keine Schritte nennt. Aufruf unter lock."""
    stages = printer["print"].get("stg")
    if not isinstance(stages, list) or not stages:
        return None, []
    tracker, stage = printer.get("preparation"), details._i(printer["print"].get("stg_cur"))
    in_stage = max(0.0, now - tracker.since) if tracker and tracker.stage == stage else 0.0
    nozzle_count = (printer.get("gmodel") or {}).get("nozzle_count") if printer.get("model_key") == job_key(printer["print"]) else None
    return vorbereitung.remaining((learn.get("preparation") or {}).get(serial) or {}, [details._i(entry) for entry in stages], stage, in_stage, nozzle_count)


def track_preparation(serial, printer, now, state, layer_number):
    """Schreibt mit, wie lange die Schritte der Vorbereitung dauern, und lernt sie am Ende je Drucker. Aufruf aus track_times."""
    tracker = printer.get("preparation")
    if not tracker:
        return
    stage = details._i(printer["print"].get("stg_cur"))
    steps = tracker.feed(now, stage, state, layer_number >= 1 and state == "RUNNING" and stage in (0, None))
    if steps:
        nozzle_count = (printer.get("gmodel") or {}).get("nozzle_count") if printer.get("model_key") == job_key(printer["print"]) else None
        vorbereitung.add(learn.setdefault("preparation", {}).setdefault(serial, {}), steps, nozzle_count); learn["dirty"] = True
        log.info("Vorbereitung gemessen: %s in %d Schritten, %s Düsen", duration_text(sum(seconds for _, seconds in steps)), len(steps), nozzle_count or "unbekannt viele")


def track_times(serial, printer):
    """Haelt Beginn, Vorhersage und Ende des Drucks fest (siehe oben). Aufruf unter lock bei jeder Meldung, nach track_layer."""
    print_state, now = printer["print"], time.time()
    state, key = print_state.get("gcode_state"), job_key(print_state)
    layer_number = details._i(print_state.get("layer_num")) or 0
    is_active = state in ACTIVE_STATES
    was_active, printer["_times_state"] = printer.get("_times_state"), (is_active if state else None)
    times = printer.get("times")
    if is_active and (not times or times["key"] != key or times.get("finished")):
        # neuer Druck. Der Beginn ist nur genau bekannt, wenn der Server den Drucker vorher nicht drucken sah.
        times = printer["times"] = {"key": key, "job": print_state.get("subtask_name"), "job_started": now if was_active is False else None,
                                    "printing_started": None, "exact": False, "hold_s": 0.0, "finished": None, "last_layer": layer_number}
        printer["preparation"] = vorbereitung.Tracker(now, was_active is False) if layer_number < 1 else None
        if was_active is False:
            log.info("Druck „%s“ beginnt", times["job"])
    if not is_active and state and not times and printer.get("archive") and printer.get("model_key") == key and printer.get("_times_looked_up") != key:
        # Der Server wurde nach dem Druckende neu gestartet: das fertige Ergebnis (echte Zeit, Vorhersagen) aus dem
        # Archivordner zurueckholen, sonst zeigt die Seite keinen Vergleich mehr. Nur ein Versuch je Druckdatei.
        printer["_times_looked_up"] = key
        try:
            with open(os.path.join(printer["archive"], TIMES_FILE_NAME), encoding="utf-8") as file:
                stored = json.load(file)
            if stored.get("key") == key and stored.get("finished"):
                times = printer["times"] = dict(stored, restored=True, last_layer=layer_number)
        except (OSError, ValueError):
            pass
    if not times or times["key"] != key:
        return
    track_preparation(serial, printer, now, state, layer_number)
    if is_active and not times.get("restored") and printer.get("archive") and printer.get("model_key") == key:
        # Nach einem Neustart des Servers mitten im Druck: Beginn und Vorhersage aus dem Archivordner zuruckholen
        times["restored"] = True
        try:
            with open(os.path.join(printer["archive"], TIMES_FILE_NAME), encoding="utf-8") as file:
                stored = json.load(file)
            if stored.get("key") == key and not stored.get("finished"):
                for field in ("job_started", "printing_started", "exact", "forecast_own_s", "forecast_changes_s", "forecast_layer", "slicer_s", "printer_remaining_min"):
                    if times.get(field) in (None, False) and stored.get(field) is not None:
                        times[field] = stored[field]
                # Unterbrechungen waehrend der Server aus war fehlen: Das Mittel je Wechsel aus diesem Druck gilt dann nicht mehr
                times["hold_s"] = max(times.get("hold_s", 0.0), stored.get("hold_s") or 0.0); times["hold_gap"] = True
        except (OSError, ValueError):
            pass
        save_times(printer)
    if is_active and not times.get("printing_started") and times.get("last_layer") == 0 and layer_number >= 1:
        times["printing_started"], times["exact"] = now, True           # die erste Schicht beginnt
        times["printer_remaining_min"] = print_state.get("mc_remaining_time")
        save_times(printer)
    times["last_layer"] = layer_number
    if is_active and times.get("printing_started") and times.get("forecast_own_s") is None and layer_number >= 1 and printer.get("model_key") == key:
        elapsed = max(0.0, now - printer["layer_start"] - held(printer)) if printer.get("layer_start") else 0.0
        forecast = own_print_seconds(serial, printer, layer_number, elapsed, with_level=False)
        if forecast:
            # Wurde die Druckdatei erst nach Beginn fertig, zaehlt die bis dahin echt vergangene Druckzeit dazu
            times["forecast_own_s"] = round(forecast[0] + (now - times["printing_started"]), 1)
            times["forecast_changes_s"] = round(forecast[1], 1); times["forecast_layer"] = layer_number
            times["slicer_s"] = printer["gmodel"].get("slicer_time_s")
            log.info("Vorhersage der Druckzeit: eigene %s (davon Wechsel %s), Slicer %s", duration_text(times["forecast_own_s"]),
                     duration_text(times["forecast_changes_s"]), duration_text(times["slicer_s"]) if times["slicer_s"] else "unbekannt")
            save_times(printer)
    if not is_active and state and not times.get("finished"):
        times["finished"] = now
        if state != "FINISH":
            times["aborted"] = True
        elif times.get("printing_started"):
            times["real_s"] = round(now - times["printing_started"], 1)
            percent = lambda seconds: (seconds - times["real_s"]) / times["real_s"] * 100
            log.info("Druck „%s“ fertig: Druckzeit echt %s (davon Unterbrechungen %s) | eigene Vorhersage %s | Slicer %s", times.get("job"),
                     duration_text(times["real_s"]), duration_text(times.get("hold_s", 0.0)),
                     f'{duration_text(times["forecast_own_s"])} ({percent(times["forecast_own_s"]):+.1f} %)' if times.get("forecast_own_s") else "keine",
                     f'{duration_text(times["slicer_s"])} ({percent(times["slicer_s"]):+.1f} %)' if times.get("slicer_s") else "unbekannt")
            # mittlere Unterbrechung je Filamentwechsel fuer kuenftige Vorhersagen merken (nur lueckenlos miterlebte Drucke)
            changes_total = sum((printer.get("gmodel") or {}).get("changes") or []) if printer.get("model_key") == key else 0
            if times.get("exact") and not times.get("hold_gap") and changes_total >= 1:
                known = learn["changes"]
                if known["count"] > 200:                 # aeltere Drucke verblassen
                    known["seconds"] *= 0.5; known["count"] *= 0.5
                known["seconds"] += times.get("hold_s", 0.0); known["count"] += changes_total; learn["dirty"] = True
        save_times(printer)


def public_times(serial, printer):
    """Zeiten des Drucks fuer die Seite. Aufruf unter lock."""
    times = printer.get("times")
    if not times or times["key"] != job_key(printer["print"]):
        return None
    now, state = time.time(), printer["print"].get("gcode_state")
    end = times.get("finished") or now
    result = {"exact": bool(times.get("exact")), "finished": bool(times.get("finished")), "aborted": bool(times.get("aborted")),
              "elapsed_s": round(end - times["job_started"]) if times.get("job_started") else None,
              "printing_elapsed_s": round(end - times["printing_started"]) if times.get("printing_started") else None,
              "preparation_s": round(times["printing_started"] - times["job_started"]) if times.get("printing_started") and times.get("job_started") else None,
              "forecast_own_s": times.get("forecast_own_s"), "forecast_changes_s": times.get("forecast_changes_s"),
              "forecast_late": (times.get("forecast_layer") or 1) > 1,
              "slicer_s": times.get("slicer_s"), "hold_s": round(times.get("hold_s", 0.0)), "real_s": times.get("real_s"), "own_remaining_s": None}
    layer_number = details._i(printer["print"].get("layer_num")) or 0
    if state in ACTIVE_STATES and printer.get("model_key") == times["key"]:
        elapsed = max(0.0, now - printer["layer_start"] - held(printer)) if printer.get("layer_start") and layer_number >= 1 else 0.0
        remaining = own_print_seconds(serial, printer, layer_number, elapsed, with_level=layer_number >= 1)
        if remaining:
            result["own_remaining_s"] = round(remaining[0]); result["own_remaining_is_whole_print"] = layer_number < 1
            # Solange der Drucker vorbereitet: Restzeit = Rest der Vorbereitung + eigene Druckzeit.
            if layer_number < 1:
                learned_seconds, unknown_stages = preparation_learned(serial, printer, now)
                if learned_seconds is not None and not unknown_stages:
                    result["preparation_remaining_s"] = round(learned_seconds); result["preparation_learned"] = True
                    return result
                result["preparation_unknown"] = len(unknown_stages)
            # Ohne Messung fuer alle angekuendigten Schritte bleibt die Angabe des Slicers. Der Drucker
            # zaehlt von der Gesamtzeit des Slicers herunter (Vorbereitung + Druckzeit); zieht man dessen Druckzeit ab,
            # bleibt der Rest der Vorbereitung.
            slicer_seconds, printer_remaining_min = (printer.get("gmodel") or {}).get("slicer_time_s"), printer["print"].get("mc_remaining_time")
            if layer_number < 1 and slicer_seconds and printer_remaining_min is not None:
                # Rest laut Drucker. Der zaehlt waehrend der Vorbereitung aber fast nicht herunter: Seine Restzeit bleibt
                # auf der Gesamtzeit stehen, bis das Startprogramm im G-Code laeuft (19.12.2026: 121 min von 16:31:48
                # bis 16:37:09, dann 120). Deshalb laeuft zusaetzlich die Uhr mit: Vorbereitung laut Slicer
                # (Gesamtzeit minus Druckzeit) minus die seit Auftragsbeginn vergangene Zeit. Es gilt der kleinere Wert.
                preparation_remaining = max(0.0, printer_remaining_min * 60 - slicer_seconds)
                slicer_total = (printer.get("gmodel") or {}).get("slicer_total_s")
                is_plausible = preparation_remaining <= 3600
                if slicer_total and slicer_total > slicer_seconds:
                    # Passen Restzeit des Druckers und geladene Druckdatei nicht zusammen (Datei des vorigen Auftrags
                    # gleichen Namens noch geladen), kaeme Unsinn heraus: mehr als die ganze Vorbereitung laut Slicer
                    # kann es nie sein.
                    preparation_total = slicer_total - slicer_seconds
                    preparation_remaining = min(preparation_remaining, preparation_total); is_plausible = True
                    if times.get("job_started"):
                        preparation_remaining = min(preparation_remaining, max(0.0, preparation_total - (now - times["job_started"])))
                if is_plausible:
                    result["preparation_remaining_s"] = round(preparation_remaining)
    return result


def track_status(serial, printer):
    """Schreibt Wechsel von Druckzustand und Schritt ins Log. Aufruf unter lock."""
    print_state = printer["print"]
    state_and_job = (print_state.get("gcode_state"), print_state.get("subtask_name"))
    if state_and_job != printer.get("_st"):
        if state_and_job[0]:
            log.info("%s: %s%s", printer.get("name") or serial, details.STATE.get(state_and_job[0], state_and_job[0]), f' – „{state_and_job[1]}“' if state_and_job[1] else "")
        printer["_st"] = state_and_job
    stage = details.stage(print_state)
    if stage.get("name") != printer.get("_stg"):
        if stage.get("name") and stage.get("pos"):
            log.info("Schritt %d von %d: %s", stage["pos"], stage["total"], stage["name"])
        printer["_stg"] = stage.get("name")


FILE_SETTLE_SECONDS = 25.0     # so lange nach Auftragsbeginn wird abgewartet, ob der Drucker die Druckdatei noch ersetzt


def model_loop():
    """Holt zu jedem laufenden Druck einmal die Druckdatei vom Drucker und bereitet den G-Code auf."""
    while True:
        time.sleep(3)
        with lock:
            jobs = [(serial, printer.get("ip"), printer.get("code"), printer["print"].get("subtask_name"), printer["print"].get("gcode_file"),
                     printer["print"].get("subtask_id"), printer["print"].get("gcode_state"), printer.get("model_key"), printer.get("model_retry", 0))
                    for serial, printer in printers.items()]
        for serial, ip, code, job, gcode_file, subtask_id, gcode_state, loaded_key, retry_after in jobs:
            if not (ip and code and job) or gcode_state in (None, "IDLE"):
                continue
            key = hashlib.sha1(f"{job}|{gcode_file}|{subtask_id}".encode()).hexdigest()[:12]     # wie job_key()
            with lock:
                printer = printers[serial]
                prepare_percent, layer_now = details._i(printer["print"].get("gcode_file_prepare_percent")), details._i(printer["print"].get("layer_num")) or 0
                file_stamp, stamp_checked_at = printer.get("model_stamp"), printer.get("model_checked", 0)
                skipped_wanted = sorted(details._i(object_id) for object_id in (printer["print"].get("s_obj") or []) if details._i(object_id) is not None)
                skipped_applied, loaded_gcode_text = printer.get("skipped") or [], printer.get("gtext")
            if key == loaded_key and skipped_wanted != skipped_applied and loaded_gcode_text:
                # Am Drucker wurde ein Bauteil abgewaehlt (oder das Programm startet mitten in so einem Druck): Der
                # Drucker laesst dessen Bahnen ab jetzt aus. Die Schichten ab der aktuellen werden ohne diese Bauteile
                # neu berechnet; die frueheren bleiben, wie sie gedruckt wurden. Solange gerechnet wird, lernt die
                # Zeitschaetzung nichts (skip_busy), und die Schicht, in der es passiert ist, zaehlt als gestoert.
                first_changed_index = max(layer_now - 1, 0)
                with lock:
                    printer = printers[serial]; printer["skip_busy"] = True; printer["disturb"] = printer.get("disturb") or "Bauteil übersprungen"
                    old_blob = (printer.get("gmodel") or {}).get("json_gz"); archive_dir = printer.get("archive")
                    skip_layer_known = not (set(skipped_wanted) & set(printer.get("skip_boot") or []))     # live miterlebt = Schicht bekannt
                try:
                    # Nach einem Neustart mitten im Druck: Im Archiv steht, ab welcher Schicht die Teile wirklich fehlen
                    try:
                        with open(os.path.join(archive_dir or "", "skips.jsonl"), encoding="utf-8") as file:
                            for record in (json.loads(line) for line in file if line.strip()):
                                if set(record["objects"]) == set(skipped_wanted):
                                    first_changed_index = min(first_changed_index, max(int(record["from_layer"]) - 1, 0)); skip_layer_known = True
                    except (OSError, ValueError, KeyError, TypeError):
                        pass
                    new_model = gcodeview.parse_gcode(loaded_gcode_text, skip=skipped_wanted, with_marks=True)
                    old_model = json.loads(gzip.decompress(old_blob))
                    if len(new_model["layers"]) != len(old_model["layers"]):
                        raise RuntimeError("Schichtzahl passt nicht")
                    old_model["layers"] = old_model["layers"][:first_changed_index] + new_model["layers"][first_changed_index:]
                    old_model["skipped"] = {"objects": skipped_wanted, "from_layer": first_changed_index + 1}
                    compressed_model = gzip.compress(json.dumps(old_model, separators=(",", ":")).encode(), 5)
                    with lock:
                        printer = printers[serial]
                        if printer.get("model_key") == key:
                            printer["gmodel"] = dict(printer["gmodel"], json_gz=compressed_model, meta_level=2, levels={},
                                               meta=[{field: layer[field] for field in META_FIELDS if field in layer} for layer in old_model["layers"]])
                            printer["skipped"] = skipped_wanted; printer["bundle"] = None; printer["skip_unknown"] = not skip_layer_known
                            printer["disturb"] = printer.get("disturb") or "Bauteil übersprungen"
                            archive_dir = printer.get("archive")
                    if archive_dir:
                        try:
                            with open(os.path.join(archive_dir, "skips.jsonl"), "a", encoding="utf-8") as file:
                                file.write(json.dumps({"t": int(time.time()), "from_layer": first_changed_index + 1, "objects": skipped_wanted}) + "\n")
                        except OSError:
                            pass
                    log.info("Bauteil übersprungen (Kennnummern %s): Schichten ab %d ohne diese Teile neu berechnet", skipped_wanted, first_changed_index + 1)
                except Exception as error:
                    log.warning("Übersprungene Bauteile %s konnten nicht eingerechnet werden: %s", skipped_wanted, error)
                    with lock:
                        printers[serial]["skipped"] = skipped_wanted          # nicht in Dauerschleife neu versuchen
                finally:
                    with lock:
                        printers[serial]["skip_busy"] = False
                continue
            if key == loaded_key:
                level_switch(serial, key)                    # Zeiten fuer die laufende Tempostufe
                # Geladen. Solange der Druck noch am Anfang steht, nachsehen, ob der Drucker die Datei inzwischen ersetzt
                # hat: Ein neuer Auftrag mit demselben Namen überschreibt die alte Datei erst während der Vorbereitung.
                # (18.12.2026: so wurde ein Druck mit acht Teilen als der vorige mit zwei Teilen angezeigt.)
                if file_stamp and layer_now < 3 and time.time() - stamp_checked_at > 20:
                    current_stamp = gcodeview.remote_stamp(ip, code, job)
                    with lock:
                        printer = printers[serial]; printer["model_checked"] = time.time()
                        if current_stamp and current_stamp != file_stamp and printer.get("model_key") == key:
                            log.warning("Druckdatei für „%s“ hat sich auf dem Drucker geändert (%s -> %s): wird neu geladen", job, file_stamp[1:], current_stamp[1:])
                            for context in learn["contexts"].values():        # was aus der falschen Datei gelernt wurde, verwerfen
                                count_before = len(context["obs"]); context["obs"] = [observation for observation in context["obs"] if observation.get("job") != key]
                                if len(context["obs"]) != count_before: learn["dirty"] = True
                            FORCE_REARCHIVE[key] = True
                            printer.update(model_key=None, gmodel=None, model_stamp=None)
                continue
            if time.time() < retry_after:
                continue
            if prepare_percent is not None and prepare_percent < 100 and layer_now < 1:
                with lock:
                    printers[serial]["model_status"] = f"Druckdatei wird noch zum Drucker übertragen ({prepare_percent} %)"
                load_progress(serial, 1, "Der Drucker empfängt die Druckdatei", prepare_percent, 100, "%")
                continue
            # Beginnt ein Auftrag gerade erst, liegt auf dem Drucker oft noch die Datei des vorigen Auftrags gleichen
            # Namens; der Drucker ersetzt sie erst in den ersten Sekunden (19.12.2026: nach 4 s). Wer sofort lädt, zeigt
            # den alten Druck und rechnet mit dessen Zeiten. Deshalb in den ersten FILE_SETTLE_SECONDS nach einem
            # miterlebten Auftragsbeginn nur laden, wenn sich die Datei schon geändert hat und seit dem vorigen Blick
            # gleich geblieben ist. Ändert sie sich nicht (derselbe Druck noch einmal), wird danach normal geladen.
            with lock:
                times = printers[serial].get("times") or {}
                job_started = times.get("job_started") if times.get("key") == key else None
            if job_started and time.time() - job_started < FILE_SETTLE_SECONDS:
                stamp_now = gcodeview.remote_stamp(ip, code, job)
                with lock:
                    printer = printers[serial]
                    watch = printer.get("file_watch")
                    if not watch or watch["key"] != key:
                        watch = printer["file_watch"] = {"key": key, "first": stamp_now, "last": None}
                    is_new_and_settled = bool(stamp_now) and stamp_now != watch["first"] and stamp_now == watch["last"]
                    watch["last"] = stamp_now
                    if not is_new_and_settled:
                        printer["model_status"] = "wartet kurz, ob der Drucker die Druckdatei noch ersetzt"
                        previous_progress = printer.get("model_progress") or {}
                        printer["model_progress"] = {"step": 1, "steps": LOAD_STEPS, "label": "Wartet kurz, ob der Drucker die Druckdatei noch ersetzt", "done": None, "total": None,
                                                     "unit": "", "detail": "", "started": previous_progress.get("started") or time.time()}
                        continue
                log.info("Druckdatei für „%s“ wurde vom Drucker ersetzt (%s -> %s): die neue wird geladen", job, (watch["first"] or ("", ""))[1:], stamp_now[1:])
            with lock:
                printers[serial]["model_status"] = "wird geladen"
            megabytes = lambda byte_count: round(byte_count / 1e6, 1)
            load_progress(serial, 2, "Druckdatei wird vom Drucker geholt", restart=not (printers[serial].get("model_progress") or {}).get("started"))
            try:
                stamp_before = gcodeview.remote_stamp(ip, code, job)
                gcode_text = gcodeview.fetch_gcode(ip, code, job, gcode_file, progress=lambda received, size, serial=serial: load_progress(
                    serial, 2, "Druckdatei wird vom Drucker geholt", megabytes(received), megabytes(size) if size else None, "MB"))
                with lock:
                    printers[serial]["model_status"] = "wird berechnet"
                gcode_megabytes = megabytes(len(gcode_text))

                def reading_progress(stage, done, total, moves_read, serial=serial):
                    moves_text = f"{moves_read:,} Bewegungen".replace(",", ".") if moves_read else ""
                    if stage == "einlesen": load_progress(serial, 3, "Bahnen und Druckzeiten werden berechnet", done, total or None, "Schicht", f"{moves_text} · {gcode_megabytes} MB G-Code".lstrip(" ·"))
                    elif stage == "zwischenspeicher": load_progress(serial, 3, "Schon einmal eingelesen: kommt aus dem Zwischenspeicher", detail=f"{gcode_megabytes} MB G-Code")
                    elif stage == "ausduennen": load_progress(serial, 4, "Punkte für die 3D-Ansicht werden ausgedünnt", detail=moves_text)
                    elif stage == "packen": load_progress(serial, 5, "Modell wird für die Ansicht gepackt", detail=moves_text)
                load_progress(serial, 3, "Bahnen und Druckzeiten werden berechnet", detail=f"{gcode_megabytes} MB G-Code")
                model, compressed_model, from_cache = model_prepared(gcode_text, progress=reading_progress)
                if not model["layers"]:
                    raise RuntimeError("G-Code enthaelt keine Schichten")
                archive_dir = archive_open(serial, job, key, gcode_text, model)
                with lock:
                    printer = printers[serial]
                    printer.update(gmodel={"json_gz": compressed_model, "layers": len(model["layers"]), "conditions": model["conditions"],
                                     "changes": filament_changes_per_layer(model), "slicer_time_s": model.get("slicer_time_s"), "slicer_total_s": model.get("slicer_total_s"),
                                     "corner": model.get("corner"), "nozzle_count": vorbereitung.nozzle_count(gcode_text[:60000]),
                                     "meta": [{field: layer[field] for field in META_FIELDS if field in layer} for layer in model["layers"]]},
                             model_key=key, model_status="bereit", model_progress=None, clock=None, clock_durations=None, last_layer=None, history=[], archive=archive_dir, bundle=None,
                             lvl=None,          # neuer Druck: Niveau beginnt wieder bei 1
                             gtext=gcode_text, skipped=[], skip_busy=False, skip_unknown=False,
                             # schon beim Laden abgewaehlt: ab welcher Schicht, weiss dann nur das Archiv
                             skip_boot=[details._i(object_id) for object_id in (printer["print"].get("s_obj") or [])],
                             model_stamp=stamp_before, model_checked=time.time())
                    raw_attach(printer, key, archive_dir)
                    context_key, label = context_of(serial, printer)
                    learned_count = len((learn["contexts"].get(context_key) or {}).get("obs", []))
                    # mit dem starten, was unter diesen Bedingungen schon gelernt wurde
                    printer["w"] = {mode: gcodeview.fit(context_rows(context_key, mode), mode) for mode in ("a", "b")}
                log.info("Druckdatei geladen: „%s“, %d Schichten, %d Bahnpunkte%s | Bedingungen: %s | bisher gelernt: %d Abschnitte",
                         job, len(model["layers"]), model["points"], " (aus dem Zwischenspeicher)" if from_cache else "", label, learned_count)
            except RuntimeError as error:
                log.warning("Druckdatei für „%s“ nicht verfügbar: %s", job, error)
                with lock:
                    printers[serial].update(gmodel=None, model_key=None, model_status=str(error), model_progress=None, model_retry=time.time() + 60)
            except Exception as error:           # Aufbereitung darf den Server nie anhalten
                log.exception("G-Code von „%s“ nicht lesbar", job)
                with lock:
                    printers[serial].update(gmodel=None, model_key=None, model_retry=time.time() + 300,
                                            model_status=f"G-Code nicht lesbar ({type(error).__name__})", model_progress=None)


def ensure_client(serial):
    with lock:
        printer = printers.get(serial)
        if not printer:
            return
        ip, code = printer.get("ip"), printer.get("code")
        existing = clients.get(serial)
        if existing and (existing[1], existing[2]) == (ip, code):
            return
        if existing:
            existing[0].loop_stop(); existing[0].disconnect()
            clients.pop(serial, None)
        if not ip:
            printer["conn"] = "IP unbekannt (Drucker im Netz noch nicht gefunden)"; return
        if not code:
            printer["conn"] = "Zugangscode fehlt"; return
        printer["conn"] = "verbindet"

    def on_connect(client, userdata, flags, reason_code, properties=None):
        with lock:
            if reason_code.is_failure:
                printers[serial]["conn"] = ("Zugangscode abgelehnt" if "auth" in str(reason_code).lower() or "password" in str(reason_code).lower()
                                            else f"Verbindung abgelehnt ({reason_code})")
                return
            printers[serial]["conn"] = "verbunden"
        log.info("Drucker %s verbunden (%s)", printers[serial].get("name") or serial, ip)
        client.subscribe(f"device/{serial}/report")
        client.publish(f"device/{serial}/request", json.dumps(
            {"pushing": {"sequence_id": "1", "command": "pushall", "version": 1, "push_target": 1}}))
        client.publish(f"device/{serial}/request", json.dumps({"info": {"sequence_id": "2", "command": "get_version"}}))

    def on_disconnect(client, userdata, flags, reason_code, properties=None):
        with lock:
            if serial in printers and printers[serial]["conn"] == "verbunden":
                printers[serial]["conn"] = "getrennt, verbinde neu"
                log.warning("Verbindung zum Drucker %s getrennt, neuer Versuch", printers[serial].get("name") or serial)

    def on_message(client, userdata, mqtt_message):
        try:
            message = json.loads(mqtt_message.payload)
        except ValueError:
            return
        if isinstance(message.get("print"), dict) or isinstance(message.get("info"), dict):
            with lock:
                if isinstance(message.get("print"), dict):
                    merge(printers[serial]["print"], {field: message["print"][field] for field in ("gcode_state", "subtask_name", "gcode_file", "subtask_id") if field in message["print"]})
                record_raw(printers[serial], message)
        if isinstance(message.get("info"), dict) and message["info"].get("module"):
            with lock:
                printers[serial]["info"] = message["info"]          # Firmware-Staende der Baugruppen
        if isinstance(message.get("print"), dict):
            with lock:
                printer = printers[serial]
                merge(printer["print"], message["print"])
                printer["last_msg"] = time.time()
                try:
                    track_status(serial, printer)
                    track_disturb(printer)
                    track_hold(printer)
                    track_layer(serial, printer)
                    track_mark(serial, printer)
                    track_clock(serial, printer)
                    track_times(serial, printer)
                except Exception:           # ein Fehler in der Auswertung darf die Verbindung zum Drucker nie beenden
                    log.exception("Auswertung einer Druckermeldung fehlgeschlagen")
                    printer["layer_seen"] = printer["print"].get("layer_num"); printer["layer_start"] = time.time()

    mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"bambu-seite-{os.getpid()}-{serial[-6:]}")
    mqtt_client.username_pw_set("bblp", code)
    tls_context = ssl.create_default_context(); tls_context.check_hostname = False; tls_context.verify_mode = ssl.CERT_NONE  # Drucker-Zertifikat ist selbst signiert
    mqtt_client.tls_set_context(tls_context)
    mqtt_client.on_connect, mqtt_client.on_disconnect, mqtt_client.on_message = on_connect, on_disconnect, on_message
    mqtt_client.reconnect_delay_set(2, 30)
    with lock:
        clients[serial] = (mqtt_client, ip, code)
    try:
        mqtt_client.connect_async(ip, 8883, keepalive=30)
        mqtt_client.loop_start()
    except OSError as error:
        with lock:
            printers[serial]["conn"] = f"nicht erreichbar ({type(error).__name__})"


def discovery_loop():
    """Bambu-Drucker melden sich alle paar Sekunden per UDP im Heimnetz (Seriennummer + IP)."""
    sockets = []
    for port in (2021, 1990):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", port)); sock.settimeout(1); sockets.append(sock)
        except OSError:
            pass
    while sockets:
        for sock in sockets:
            try:
                datagram, sender = sock.recvfrom(4096)
            except OSError:
                continue
            announcement = {}
            for line in datagram.decode("utf-8", "replace").splitlines():
                if ":" in line:
                    name, value = line.split(":", 1); announcement[name.strip().lower()] = value.strip()
            serial = announcement.get("usn")
            with lock:
                ip_changed = serial in printers and printers[serial].get("ip") != sender[0]
            if ip_changed:
                log.info("Drucker %s im Netz gefunden: %s", serial, sender[0])
                set_printer(serial, ip=sender[0])


# ---------------------------------------------------------------- Bambu-Konto (nur fuer den Zugangscode)

def api(path, body=None, token=None):
    """Aufruf der Bambu-Konto-API. Gibt (http_status, json) zurueck; protokolliert nichts."""
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(API + path, data=None if body is None else json.dumps(body).encode(),
                                 method="GET" if body is None else "POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw_body, http_status = response.read(), response.status
    except urllib.error.HTTPError as error:
        raw_body, http_status = error.read(), error.code
    except OSError as error:
        return 0, {"error": str(error)}
    try:
        return http_status, json.loads(raw_body or b"{}")
    except ValueError:
        return http_status, {"error": "Antwort ist kein JSON (evtl. von Bambu abgewiesen)"}


def cloud_refresh():
    """Druckerliste samt Zugangscode aus dem Bambu-Konto holen."""
    try:
        with open(TOKEN_FILE, encoding="utf-8") as file:
            token = json.load(file).get("token")
    except (OSError, ValueError):
        token = None
    if not token:
        cloud["status"] = "nicht angemeldet"; return False, "Nicht angemeldet."
    http_status, reply = api("/v1/iot-service/api/user/bind", token=token)
    if http_status != 200:
        cloud["status"] = "Anmeldung abgelaufen" if http_status in (401, 403) else f"nicht erreichbar (HTTP {http_status})"
        return False, f"Druckerliste nicht abrufbar (HTTP {http_status})."
    devices = reply.get("devices") or []
    for device in devices:
        set_printer(device["dev_id"], name=device.get("name", ""), model=device.get("dev_product_name", ""), code=device.get("dev_access_code", ""))
    cloud["status"] = "angemeldet"
    log.info("Bambu-Konto: %d Drucker abgerufen, Zugangscode aktualisiert", len(devices))
    return True, f"{len(devices)} Drucker im Konto gefunden."


def login_send_code(email):
    http_status, reply = api("/v1/user-service/user/sendemail/code", {"email": email, "type": "codeLogin"})
    if http_status == 200:
        return True, "Code wurde per E-Mail verschickt."
    return False, f"Bambu hat abgelehnt (HTTP {http_status}): {reply.get('message') or reply.get('error') or ''}"


def login_with_code(email, mail_code):
    http_status, reply = api("/v1/user-service/user/login", {"account": email, "code": mail_code})
    token = reply.get("accessToken")
    if http_status != 200 or not token:
        log.warning("Bambu-Anmeldung fehlgeschlagen (HTTP %s)", http_status)
        return False, f"Anmeldung fehlgeschlagen (HTTP {http_status}): {reply.get('message') or reply.get('error') or reply.get('loginType') or ''}"
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(TOKEN_FILE, "w", encoding="utf-8") as file:
        json.dump({"token": token, "refresh_token": reply.get("refreshToken", ""),
                   "expires_at": int(time.time()) + int(reply.get("expiresIn") or 0)}, file)
    ok, message = cloud_refresh()
    return ok, ("Angemeldet. " + message) if ok else message


# ---------------------------------------------------------------- Ausgabe fuer die Seite

def round_to_tenth(value):
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return None


def spool_colours(print_state):
    """Echte Spulenfarbe je Slicer-Filament, wie der Drucker sie meldet: Liste, Index = Filamentnummer im Slicer ab 0,
    Wert "#RRGGBB" oder None. Der Drucker meldet unter "mapping" je Filament des laufenden Auftrags die Kennung der
    Quelle (65535 = nicht benutzt); dieselbe Kennung steht als "snow" bei den Einträgen unter device.nozzle.info samt
    Farbe. Fehlt das, wird das untere Byte der Kennung als Fachnummer des Filamentwechslers gelesen."""
    def hex_colour(value):
        value = str(value or "")
        return "#" + value[:6].upper() if re.fullmatch(r"[0-9A-Fa-f]{6,8}", value) and value[6:8].upper() != "00" else None
    colour_by_source = {}
    for nozzle in (((print_state.get("device") or {}).get("nozzle") or {}).get("info") or []):
        if isinstance(nozzle, dict) and nozzle.get("snow") is not None:
            colour_by_source[nozzle["snow"]] = hex_colour(nozzle.get("color_m"))
    tray_colours = {}
    for unit in ((print_state.get("ams") or {}).get("ams") or []):
        for tray in (unit.get("tray") or []):
            try:
                tray_colours[(int(unit.get("id", 0)), int(tray.get("id")))] = hex_colour(tray.get("tray_color"))
            except (TypeError, ValueError):
                pass
    colours = []
    for source_code in (print_state.get("mapping") or []):
        colour = None
        if isinstance(source_code, int) and source_code != 65535:
            colour = colour_by_source.get(source_code) or tray_colours.get((0, source_code & 0xFF))
        colours.append(colour)
    return colours


def learn_info(serial, printer):
    """Was unter den aktuellen Bedingungen schon gelernt wurde (fuer die Anzeige). Aufruf unter lock."""
    if not printer.get("gmodel"):
        return None
    key, label = context_of(serial, printer)
    observations = (learn["contexts"].get(key) or {}).get("obs", [])
    weight_count = len(gcodeview.DEFAULTS["b"])
    support_b = [round(sum(observation["b"][index] for observation in observations), 1) for index in range(weight_count)]
    support = {"a": [0.0] * len(gcodeview.DEFAULTS["a"]), "b": support_b}
    counts = [sum(1 for observation in observations if observation["b"][index] >= 1) for index in range(gcodeview.NK)]
    total_layers = sum(len(context["obs"]) for context in learn["contexts"].values())
    lead = learn["lead"].get(serial) or {}
    lead_pairs = lead.get("n", 0)
    lead_info = {"mm": gcodeview.LEAD_CANDIDATES_MM[lead_index(serial)], "pairs": lead_pairs,
                 "error_s": round((lead["sums"][lead_index(serial)] / lead_pairs) ** 0.5, 2) if lead_pairs else None,
                 "error_without_s": round((lead["sums"][0] / lead_pairs) ** 0.5, 2) if lead_pairs else None}
    return {"label": label, "layers": len(observations), "prints": len({observation.get("job") for observation in observations}), "support": support,
            "count": counts, "all_layers": total_layers, "all_contexts": len(learn["contexts"]), "lead": lead_info}


def public_state():
    """Nur unkritische Felder, niemals Zugangscode oder Token."""
    printer_states = []
    with lock:
        for serial, printer in printers.items():
            print_state = printer.get("print", {})
            trays = details.trays(print_state)
            model_code = details.printer_type(printer.get("info"), printer.get("model"))      # Kurzname des Modells, "" wenn unbekannt
            rtsp = str((print_state.get("ipcam") or {}).get("rtsp_url", ""))
            printer_states.append({
                "id": serial, "name": printer.get("name"), "model": printer.get("model") or details.TYPE_LABEL.get(model_code, model_code),
                "conn": printer.get("conn"), "ip_known": bool(printer.get("ip")),
                "age_s": int(time.time() - printer["last_msg"]) if printer.get("last_msg") else None,
                "state": print_state.get("gcode_state"), "job": print_state.get("subtask_name"),
                "stage": details.stage(print_state),
                "percent": print_state.get("mc_percent"), "remaining_min": print_state.get("mc_remaining_time"),
                "layer": print_state.get("layer_num"), "layers": print_state.get("total_layer_num"),
                # Düse im Druckkopf: bei Düsenwechslern stimmt "nozzle_temper" nach einem Wechsel nicht (details.nozzle_temp)
                "nozzle": round_to_tenth(details.nozzle_temp(print_state)[0]), "nozzle_target": round_to_tenth(details.nozzle_temp(print_state)[1]),
                "bed": round_to_tenth(print_state.get("bed_temper")), "bed_target": round_to_tenth(print_state.get("bed_target_temper")),
                # Bauraum: der H3C meldet ihn gepackt unter device.ctc.info.temp (untere 16 Bit Ist, obere Soll)
                # UNGETESTET (Anpassung 3 von 7, 19.12.2026): A1, A1 mini, P1P und P1S haben keinen Fühler im Bauraum und
                # senden in "chamber_temper" nur einen Scheinwert (OctoEverywhere, ha-bambulab). Bei diesen Modellen
                # wird er gar nicht gezeigt; vorher nur ausgeblendet, wenn er genau 5 war.
                "chamber": details._temp2(((print_state.get("device") or {}).get("ctc") or {}).get("info", {}).get("temp"))[0]
                           if ((print_state.get("device") or {}).get("ctc") or {}).get("info")
                           else (round_to_tenth(print_state.get("chamber_temper")) if round_to_tenth(print_state.get("chamber_temper")) not in (None, 5.0)
                                 and model_code not in details.NO_CHAMBER_SENSOR else None),
                "chamber_target": details._temp2(((print_state.get("device") or {}).get("ctc") or {}).get("info", {}).get("temp"))[1] or None,
                "trays": trays, "camera": camera_kind(print_state) is not None, "status": details.status(print_state, model_code),
                "speed": print_state.get("spd_mag") or 100,
                "spool_colours": spool_colours(print_state),
                "w": printer.get("w") or gcodeview.DEFAULTS, "w_default": gcodeview.DEFAULTS, "level": round(level_of(printer), 3),
                "first_layer_factor": round(first_layer_factor_for(context_of(serial, printer)[0], (printer.get("w") or gcodeview.DEFAULTS)["b"]), 4) if printer.get("gmodel") else 1.0,
                "types": gcodeview.TIME_NAMES, "learn": learn_info(serial, printer),
                "corner": (printer.get("gmodel") or {}).get("corner") or [gcodeview.CF_LO, gcodeview.CF_HI], "acceleration": [gcodeview.ACC_LO, gcodeview.ACC_HI],
                "last_layer": printer.get("last_layer"), "history": (printer.get("history") or [])[-200:],
                # reine Druckzeit in dieser Schicht: ohne die Zeit, in der der Drucker z. B. die Düse gewechselt hat
                "layer_elapsed_s": round(max(0.0, time.time() - printer["layer_start"] - held(printer) - layer_start_lead(serial, printer)), 1) if printer.get("layer_start") else None,
                "mark": public_mark(serial, printer),
                # gerechnete Dauer der laufenden Schicht in Sekunden, auf der laufenden Tempostufe (siehe clock_durations)
                "layer_estimate_s": layer_estimate(serial, printer),
                # Stand der Uhr der Animation: Schicht (ab 0), Stelle darin, und wie schnell sie laeuft (siehe uhr.position)
                "clock": uhr.position(printer["clock"], time.time()) if printer.get("clock") and printer.get("gmodel") else None,
                "hold": printer.get("hold_cause") if printer.get("hold_since") else None,
                "times": public_times(serial, printer),
                "view": {"status": printer.get("model_status", ""), "skipped": printer.get("skipped") or [], "skip_unknown": bool(printer.get("skip_unknown")),
                         "progress": dict(printer["model_progress"], elapsed_s=round(time.time() - printer["model_progress"]["started"], 1)) if printer.get("model_progress") and not printer.get("model_key") else None,
                         "key": (printer.get("model_key") + ("-" + "-".join(map(str, printer["skipped"])) if printer.get("skipped") else "")) if printer.get("model_key") else None,
                          "layers": (printer.get("gmodel") or {}).get("layers")},
                "cam_streaming": active_camera_streams.get(serial, 0) > 0,
            })
    try:
        page_version = int(os.path.getmtime(os.path.join(BASE, "web", "index.html")))      # die Seite laedt sich neu, wenn sich diese Zahl aendert
    except OSError:
        page_version = 0
    return {"cloud": cloud["status"], "setup_required": not printer_states, "printers": printer_states, "page": page_version}


def camera_kind(print_state):
    """Auf welchem Weg dieser Drucker sein Kamerabild liefert: "rtsp" (Videostrom, Port 322), "tcp6000" (Einzelbilder,
    Port 6000; P1/A1) oder None. Drucker mit Videostrom nennen dessen Adresse in ipcam.rtsp_url ("disable", wenn
    "LAN Only Liveview" aus ist); die kleineren Modelle haben das Feld nicht."""
    camera = print_state.get("ipcam")
    if not isinstance(camera, dict):
        return None
    url = str(camera.get("rtsp_url", ""))
    if url.startswith("rtsp"):
        return "rtsp"
    if "rtsp_url" not in camera and camera.get("ipcam_dev") in ("1", 1, None):
        return "tcp6000"
    return None


def camera_source(serial):
    """Generator mit JPEG-Bildern der Kamera oder None."""
    with lock:
        printer = printers.get(serial)
        if not printer or not printer.get("ip") or not printer.get("code"):
            return None
        kind, ip, code = camera_kind(printer["print"]), printer["ip"], printer["code"]
    if kind == "rtsp":
        url = f"rtsps://bblp:{code}@{ip}:322/streaming/live/1"
        if camlib.av is not None:
            return camlib.frames_rtsp(url)
        return ffmpeg_frames(url) if os.path.isfile(FFMPEG) else None
    if kind == "tcp6000":
        return camlib.frames_tcp6000(ip, code)
    return None


def ffmpeg_frames(url):
    """Ersatzweg ohne PyAV: ffmpeg wandelt den Videostrom in Einzelbilder (nur wenn ffmpeg installiert ist)."""
    process = subprocess.Popen([FFMPEG, "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp", "-tls_verify", "0",
                          "-i", url, "-an", "-vf", "fps=8,scale=1280:-2", "-q:v", "6", "-f", "image2pipe", "-c:v", "mjpeg", "-"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    last_data_time = [time.time()]

    def watchdog():
        while process.poll() is None:
            if time.time() - last_data_time[0] > camlib.TIMEOUT:
                process.kill()
            time.sleep(1)
    threading.Thread(target=watchdog, daemon=True).start()
    buffer = b""
    try:
        while True:
            chunk = process.stdout.read1(65536)
            if not chunk:
                return
            last_data_time[0] = time.time(); buffer += chunk
            while True:
                jpeg_start = buffer.find(b"\xff\xd8"); jpeg_end = buffer.find(b"\xff\xd9", jpeg_start + 2) if jpeg_start >= 0 else -1
                if jpeg_end < 0:
                    break
                yield buffer[jpeg_start:jpeg_end + 2]; buffer = buffer[jpeg_end + 2:]
    finally:
        process.kill()


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def send_json(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/optimize":
            with lock:
                self.send_json({field: optim[field] for field in ("status", "done", "total", "result", "t")}
                               | {"active": optimieren.label(gcodeview.FIT_OPTS or gcodeview.FIT_DEFAULT),
                                  "factory": gcodeview.FIT_OPTS is None})
            return
        if path == "/":
            with open(os.path.join(BASE, "web", "index.html"), "rb") as file:
                body = file.read()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif path in STATIC_FILES or re.fullmatch(r"/three-zusatz/[A-Za-z]+\.js", path) and os.path.isfile(os.path.join(BASE, "web", path[1:])):
            # Ansicht "Realistisch" mit three.js und dessen Zusatzdateien: wird von der Seite erst bei Bedarf geholt
            with open(os.path.join(BASE, "web", path[1:]), "rb") as file:
                body = file.read()
            self.send_response(200); self.send_header("Content-Type", "text/javascript; charset=utf-8")
            self.send_header("Cache-Control", "no-cache"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif path == "/api/state":
            self.send_json(public_state())
        elif path.startswith("/api/details/") or path.startswith("/api/raw/"):
            want_raw = path.startswith("/api/raw/")
            with lock:
                printer = printers.get(path.rsplit("/", 1)[1])
                if not printer:
                    self.send_error(404); return
                # Die Statusmeldung des Druckers enthaelt weder Zugangscode noch Anmeldedaten
                result = json.loads(json.dumps(printer["print"])) if want_raw else details.build(printer["print"], printer.get("info"))
            self.send_json(result)
        elif path.startswith("/api/uhr/"):                    # Anzeige der Uhr: was sie gerade tut, letzte Marke, Verlauf
            with lock:
                printer = printers.get(path[9:])
                result = uhr.details(printer["clock"], time.time()) if printer and printer.get("clock") else None
            self.send_json({"clock": result})
        elif path.startswith("/api/model/"):
            with lock:
                model = (printers.get(path[11:]) or {}).get("gmodel")
            if not model:
                self.send_error(404); return
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "gzip"); self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(model["json_gz"]))); self.end_headers(); self.wfile.write(model["json_gz"])
        elif path.startswith("/cam/"):
            self.camera(path[5:])
        elif path.startswith("/api/timelapse/"):
            query = urllib.parse.parse_qs(self.path.partition("?")[2])
            self.timelapse(path[15:], query.get("download") == ["1"], (query.get("speicher") or [""])[0])
        elif path == "/api/diagnose/download":       # Diagnosedatei erzeugen und dem Browser zum Speichern geben
            import tempfile
            try:
                with tempfile.TemporaryDirectory() as temporary_folder:
                    diagnose_path = diagnose(temporary_folder)
                    self.send_file(diagnose_path, "application/zip", os.path.basename(diagnose_path))
            except OSError:
                pass                               # Browser hat den Abruf abgebrochen
            except Exception:
                log.exception("Diagnosedatei fehlgeschlagen")
                self.send_error(500, "Diagnosedatei konnte nicht erstellt werden")
        else:
            self.send_error(404)

    def send_file(self, file_path, content_type, download_name=None):
        """Liefert eine Datei aus, auch in Teilen (Range): Der Browser braucht das zum Vorspulen in einem Video."""
        size = os.path.getsize(file_path); first, last = 0, size - 1
        requested_range = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", "").strip())
        partial = False
        if requested_range and (requested_range.group(1) or requested_range.group(2)) and size:
            if requested_range.group(1):
                first = int(requested_range.group(1)); last = min(int(requested_range.group(2)), size - 1) if requested_range.group(2) else size - 1
            else:                                   # "bytes=-500": die letzten 500 Bytes
                first = max(0, size - int(requested_range.group(2)))
            if first > last or first >= size:
                self.send_response(416); self.send_header("Content-Range", f"bytes */{size}"); self.end_headers(); return
            partial = True
        self.send_response(206 if partial else 200); self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes"); self.send_header("Content-Length", str(last - first + 1 if size else 0))
        if partial:
            self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.send_header("Cache-Control", "private, max-age=3600"); self.end_headers()
        try:
            with open(file_path, "rb") as file:
                file.seek(first); remaining = last - first + 1
                while remaining > 0:
                    chunk = file.read(min(262144, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk); remaining -= len(chunk)
        except (ConnectionError, OSError):
            pass                                    # der Browser hat abgebrochen (z. B. beim Vorspulen)

    def timelapse(self, rest, as_download, storage):
        """/api/timelapse/<Seriennummer>                 Liste der Zeitraffer in einem Speicher des Druckers
           /api/timelapse/<Seriennummer>/thumb/<Name>    Vorschaubild
           /api/timelapse/<Seriennummer>/video/<Name>    Video (mit ?download=1 zum Speichern)
           Jeweils mit ?speicher=intern oder ?speicher=extern; ohne Angabe gilt der erste erreichbare Speicher."""
        parts = rest.split("/")
        serial = parts[0]
        with lock:
            printer = printers.get(serial)
            ip, code, printer_name = (printer or {}).get("ip"), (printer or {}).get("code"), (printer or {}).get("name")
        if not printer:
            self.send_error(404); return
        wants_list = len(parts) == 1
        if not ip or not code:
            if wants_list:
                self.send_json({"printer": printer_name, "videos": [], "storages": [], "error": "Adresse oder Zugangscode des Druckers fehlt."})
            else:
                self.send_error(404)
            return
        available = []
        try:
            available = zeitraffer.available_storages(serial, ip, code)
            if storage not in available:
                storage = available[0]
            videos = zeitraffer.list_videos(serial, ip, code, storage)
            if wants_list:
                zeitraffer.prefetch_thumbnails(DATA_DIR, serial, ip, code, videos, log)
                jobs = zeitraffer.jobs_from_archive(ARCHIVE_DIR)
                self.send_json({"printer": printer_name, "storages": available, "storage": storage,
                                "videos": [{"name": video["name"], "size": video["size"], "started": video["started"],
                                            "job": zeitraffer.job_at(jobs, video["started"])} for video in videos],
                                "ratio": zeitraffer.aspect_ratio(DATA_DIR, serial, ip, code, videos, log)})
                return
            if len(parts) != 3 or parts[1] not in ("thumb", "video"):
                self.send_error(404); return
            name = urllib.parse.unquote(parts[2])
            video = next((video for video in videos if video["name"] == (name if parts[1] == "video" else name[:-4] + os.path.splitext(video["name"])[1])), None)
            if not video:
                self.send_error(404); return
            if parts[1] == "thumb":
                self.send_file(zeitraffer.local_file(DATA_DIR, serial, ip, code, video, thumbnail=True), "image/jpeg")
            else:
                file_path = zeitraffer.local_file(DATA_DIR, serial, ip, code, video)
                self.send_file(file_path, "video/mp4" if video["name"].endswith(".mp4") else "video/x-msvideo", video["name"] if as_download else None)
        except Exception as error:               # Drucker nicht erreichbar, Datei inzwischen geloescht, ...
            log.warning("Zeitraffer von %s nicht abrufbar: %s: %s", printer_name or "Drucker", type(error).__name__, str(error)[:120])
            if wants_list:
                self.send_json({"printer": printer_name, "videos": [], "storages": available, "storage": storage,
                                "error": "Der Speicher des Druckers ist gerade nicht erreichbar."})
            else:
                try:
                    self.send_error(502)
                except Exception:
                    pass

    def do_POST(self):
        # Nur von der eigenen Seite aus (kein fremder Ursprung)
        origin = self.headers.get("Origin", "")
        # (lauscht der Server im Heimnetz, gilt die Adresse, unter der die Seite selbst aufgerufen wurde)
        if origin and origin not in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}", "http://" + self.headers.get("Host", "")):
            self.send_error(403); return
        try:
            request_data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
        except ValueError:
            self.send_error(400); return
        text_field = lambda field: str(request_data.get(field, "")).strip()
        if self.path == "/api/login/code":
            ok, message = login_send_code(text_field("email"))
        elif self.path == "/api/login":
            ok, message = login_with_code(text_field("email"), text_field("code"))
        elif self.path == "/api/printer":            # Eintrag von Hand, ganz ohne Bambu-Konto
            typed_serial, ip, code = text_field("serial").strip().upper(), text_field("ip").strip(), text_field("code").strip()
            if not ip or not code:
                ok, message = False, "IP-Adresse und Zugangscode werden gebraucht."
            else:
                real_serial, error_text = probe_printer(ip, code)
                if error_text:
                    ok, message = False, error_text
                elif not real_serial and not typed_serial:
                    ok, message = False, "Der Drucker hat sich verbunden, aber noch nichts gemeldet. Bitte zusätzlich die Seriennummer eintragen."
                else:
                    set_printer(real_serial or typed_serial, ip=ip, code=code)
                    ok, message = True, "Drucker eingetragen."
                    if real_serial and typed_serial and typed_serial != real_serial:
                        message = f"Drucker eingetragen. Die Seriennummer war vertippt und wurde berichtigt: {real_serial}"
                        log.info("Eingetippte Seriennummer %s berichtigt auf %s", typed_serial, real_serial)
        elif self.path == "/api/diagnose":           # Diagnosedatei auf den Desktop legen und den Ordner zeigen
            try:
                diagnose_path = diagnose()
                ok, message = True, f"Die Diagnosedatei liegt hier:\n{diagnose_path}\n\nSeriennummern, Adressen und Zugangsdaten sind darin unkenntlich gemacht."
                try:
                    subprocess.Popen(["explorer", "/select,", diagnose_path])
                except OSError:
                    pass
            except Exception as error:
                log.exception("Diagnosedatei fehlgeschlagen")
                ok, message = False, f"Die Diagnosedatei konnte nicht erstellt werden ({type(error).__name__})."
        elif self.path == "/api/printer/remove":     # falsch eingetragenen Drucker wieder entfernen
            with lock:
                removed = printers.pop(text_field("serial"), None)
                client_entry = clients.pop(text_field("serial"), None)
            if client_entry:
                try:
                    client_entry[0].loop_stop(); client_entry[0].disconnect()
                except Exception:
                    pass
            if removed is not None:
                save_printers()
                log.info("Drucker %s entfernt", text_field("serial"))
            ok, message = removed is not None, "Drucker entfernt." if removed is not None else "Diesen Drucker gibt es nicht."
        elif self.path == "/api/optimize":           # Formel mit den gelernten Messungen durchrechnen
            ok, message = optimize_start()
        elif self.path == "/api/optimize/apply":     # durchgerechnete Variante übernehmen
            ok, message = optimize_apply(text_field("id"))
        elif self.path == "/api/light":              # Bauraumlicht schalten
            # Der einzige Steuerbefehl, den der Drucker ohne Entwicklermodus von einem fremden Programm annimmt
            # (am H3C ausprobiert am 19.12.2026; Pause, Tempostufe und G-Code-Zeilen lehnt er als unsigniert ab).
            with lock:
                client_entry = clients.get(text_field("serial"))
            if not client_entry:
                ok, message = False, "Der Drucker ist nicht verbunden."
            else:
                light_mode = "on" if request_data.get("on") else "off"
                publish_info = client_entry[0].publish(f"device/{text_field('serial')}/request", json.dumps({"system": {
                    "sequence_id": str(int(time.time()) % 100000), "command": "ledctrl", "led_node": "chamber_light", "led_mode": light_mode,
                    "led_on_time": 500, "led_off_time": 500, "loop_times": 0, "interval_time": 0}}))
                ok = publish_info.rc == 0
                message = f"Licht {'an' if light_mode == 'on' else 'aus'}." if ok else "Der Befehl konnte nicht gesendet werden."
                log.info("Licht %s geschaltet (%s)", "an" if light_mode == "on" else "aus", "gesendet" if ok else "Senden fehlgeschlagen")
        else:
            self.send_error(404); return
        self.send_json({"ok": ok, "message": message})

    def camera(self, serial):
        frames = camera_source(serial)
        if frames is None:
            self.send_error(503, "Kamera nicht verfuegbar"); return
        # Der Strom laeuft nur, solange der Browser das Bild anzeigt. Der Drucker laesst nur einen Zuschauer zu:
        # uebernimmt z. B. Bambu Studio die Kamera, bleiben die Bilder aus und der Generator endet von selbst.
        log.info("Kamerabild gestartet")
        with lock:
            active_camera_streams[serial] = active_camera_streams.get(serial, 0) + 1
        try:
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace;boundary=bild")
            self.send_header("Cache-Control", "no-store"); self.end_headers()
            for jpeg in frames:
                self.wfile.write(b"--bild\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
        except OSError:
            pass                                   # Browser hat das Bild geschlossen
        except Exception as error:                     # Kamera nicht erreichbar, Strom abgebrochen, unbekanntes Format ...
            log.warning("Kamerabild abgebrochen: %s", type(error).__name__)
        finally:
            try:
                frames.close()
            except Exception:
                pass
            log.info("Kamerabild beendet")
            with lock:
                active_camera_streams[serial] -= 1


def diagnose(dest_dir=None):
    """Diagnosedatei schreiben (ZIP) und ihren Pfad zurueckgeben. Fuer die Fehlersuche bei einem Drucker, den der
    Entwickler nicht vor sich hat: Protokoll, Zustand, die Rohdaten des Druckers und die Dateiliste auf seinem
    Speicher. Seriennummern, Adressen, Kontonamen und Zugangsdaten werden unkenntlich gemacht; der Zugangscode steht
    ohnehin nirgends in diesen Daten. Dateinamen der Druckauftraege bleiben lesbar."""
    import platform, zipfile
    secret_keys = ("sn", "serial", "dev_id", "ip", "url", "ssid", "mac", "user", "nick", "account", "token", "uid", "email")
    with lock:
        snapshot = {serial_number: (dict(printer), json.loads(json.dumps(printer["print"]))) for serial_number, printer in printers.items()}
    hidden_values = set()
    for serial, (printer, _) in snapshot.items():
        hidden_values.update(str(value) for value in (serial, printer.get("ip"), printer.get("code")) if value)

    def scrub(node, key=""):
        if isinstance(node, dict):
            return {child_key: scrub(child_value, child_key) for child_key, child_value in node.items()}
        if isinstance(node, list):
            return [scrub(item, key) for item in node]
        key_lower = key.lower()
        if node not in (None, "", 0) and not isinstance(node, bool) and any(key_lower == secret_key or key_lower.endswith("_" + secret_key) or key_lower.startswith(secret_key + "_") for secret_key in secret_keys):
            return "***"           # auch Zahlen: manche Modelle melden die Netzadresse als Zahl
        if isinstance(node, str):
            for hidden_value in hidden_values:
                node = node.replace(hidden_value, "***")
        return node

    dest_dir = dest_dir or os.path.join(os.path.expanduser("~"), "Desktop")
    if not os.path.isdir(dest_dir):
        dest_dir = ROOT
    path = os.path.join(dest_dir, time.strftime("BambuMonitor-Diagnose-%Y%m%d-%H%M%S.zip"))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive_zip:
        archive_zip.writestr("LIESMICH.txt", "Diagnosedatei von Bambu Monitor.\nSeriennummern, Adressen und Zugangsdaten sind durch *** ersetzt.\n"
                                   "Die Namen der Druckaufträge stehen lesbar darin.\n")
        archive_zip.writestr("programm.json", json.dumps({"verpackt": FROZEN, "python": sys.version, "system": platform.platform(),
                                                 "video": getattr(camlib.av, "__version__", None), "zeit": time.strftime("%Y-%m-%d %H:%M:%S")}, indent=1))
        try:
            archive_zip.writestr("zustand.json", json.dumps(scrub(public_state()), ensure_ascii=False, indent=1))
        except Exception as error:
            archive_zip.writestr("zustand-fehler.txt", repr(error))
        for printer_number, (serial, (printer, raw_state)) in enumerate(snapshot.items(), 1):
            archive_zip.writestr(f"drucker{printer_number}-rohdaten.json", json.dumps(scrub(raw_state), ensure_ascii=False, indent=1))
            archive_zip.writestr(f"drucker{printer_number}-info.json", json.dumps(scrub({"modell": printer.get("model"), "verbindung": printer.get("conn"), "kamera": camera_kind(raw_state),
                                                                 "druckdatei": printer.get("model_status"), "bedingungen": (printer.get("gmodel") or {}).get("conditions")}),
                                                          ensure_ascii=False, indent=1))
            lines = []
            if printer.get("ip") and printer.get("code"):       # Dateiliste: wo legt dieses Modell die Druckdatei ab?
                tls_context = ssl.create_default_context(); tls_context.check_hostname = False; tls_context.verify_mode = ssl.CERT_NONE
                ftp = gcodeview.ImplicitFTPS(context=tls_context)
                try:
                    ftp.connect(printer["ip"], 990); ftp.login("bblp", printer["code"]); ftp.prot_p()
                    for folder in ("/", "/cache", "/model", "/timelapse"):
                        listing = []
                        try:
                            ftp.retrlines("LIST " + folder, listing.append)
                            lines += [f"== {folder}"] + listing[:200]
                        except Exception as error:
                            lines.append(f"== {folder}: {type(error).__name__}")
                except Exception as error:
                    lines.append(f"Dateizugriff nicht möglich: {type(error).__name__}")
                finally:
                    try:
                        ftp.close()
                    except Exception:
                        pass
            archive_zip.writestr(f"drucker{printer_number}-dateien.txt", scrub("\n".join(lines)))
        for name in ("server.log", "server.log.1"):
            log_path = os.path.join(LOG_DIR, name)
            if os.path.isfile(log_path):
                with open(log_path, encoding="utf-8", errors="replace") as log_file:
                    archive_zip.writestr("protokoll/" + name, scrub(log_file.read()))
    log.info("Diagnosedatei geschrieben: %s", path)
    return path


class Server(ThreadingHTTPServer):
    """Wie ThreadingHTTPServer, aber ohne Wiederverwendung der Adresse. Unter Windows erlaubt die sonst uebliche
    Einstellung, einen schon belegten Port ein zweites Mal zu oeffnen: Das Oeffnen gelingt scheinbar, und die Anfragen
    landen weiter beim Programm, das den Port zuerst hatte. So zeigte die App am 18.12.2026 unbemerkt die Seite des
    schon laufenden Servers. Jetzt schlaegt das Oeffnen fehl, und die App nimmt den naechsten freien Port."""
    # Windows: Wiederverwenden würde einen zweiten Server auf demselben Port zulassen, deshalb aus. Linux lässt das
    # ohnehin nicht zu; dort muss es an sein, sonst bleibt der Port nach einem Neustart eine Weile gesperrt.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def start(block=True):
    """Server starten. block=False: im Hintergrund weiterlaufen und den benutzten Port zurueckgeben (fuer die App)."""
    global PORT
    load_printers()
    load_formel()
    learn_load()
    threading.Thread(target=learn_saver, daemon=True).start()
    threading.Thread(target=preparation_from_archive, daemon=True).start()
    with lock:
        serials = list(printers)
    for serial in serials:
        ensure_client(serial)
    threading.Thread(target=discovery_loop, daemon=True).start()
    threading.Thread(target=model_loop, daemon=True).start()
    threading.Thread(target=cloud_refresh, daemon=True).start()   # Zugangscode auffrischen, falls angemeldet
    http_server, bind_error = None, None
    for port in [PORT] + ([PORT + offset for offset in range(1, 30)] if not block else []):
        try:
            http_server = Server((HOST, port), Handler)
            PORT = port
            break
        except OSError as error:
            bind_error = error
    if http_server is None:
        log.error("Port %d ist belegt, läuft der Server schon? (%s)", PORT, bind_error)
        raise SystemExit(1)
    log.info("Server startet (http://%s:%d) | Daten in %s", HOST, PORT, ROOT)
    if block:
        http_server.serve_forever()
    threading.Thread(target=http_server.serve_forever, daemon=True).start()
    return PORT


if __name__ == "__main__":
    start()
