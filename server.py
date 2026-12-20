"""Lokale Testseite fuer Bambu-Drucker - alles direkt vom Drucker, ohne Bambu-Plugin.

  Druckerdaten : MQTT  (Port 8883)  direkt vom Drucker
  Kamera       : RTSPS (Port 322)   direkt vom Drucker, nur auf Anfrage (ffmpeg -> MJPEG)
  3D-Ansicht   : FTPS  (Port 990)   Druckdatei vom USB-Stick des Druckers, G-Code in Schichten zerlegt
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
learn = {"contexts": {}, "dirty": False}   # Bedingungen (Drucker|Material|Duese|Profil|Tempo) -> gemessene Schichten
MAX_OBS = 800
BUNDLE_MIN = 20.0     # s: kuerzere Schichten werden zum Lernen mit den folgenden zusammengefasst, weil der Drucker
                      # Schichtwechsel nur etwa im Sekundentakt meldet (bei 5 s waeren das 20 % Messfehler)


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
                            or os.path.getsize(os.path.join(archive_dir, "plate.gcode.gz")) < 100 or FORCE_REARCHIVE.pop(key, None):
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
        with gzip.open(os.path.join(archive_dir, "plate.gcode.gz"), "wt", encoding="utf-8", newline="\n") as file:
            file.write(text)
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


def learn_load():
    try:
        with open(LEARN_FILE, encoding="utf-8") as file:
            stored = json.load(file)
            learn["contexts"] = stored.get("contexts", {})
            learn["changes"] = stored.get("changes") or {"seconds": 0.0, "count": 0}
    except (OSError, ValueError):
        learn["contexts"] = {}
    learn.setdefault("changes", {"seconds": 0.0, "count": 0})      # gemessene Unterbrechungen je Filamentwechsel (siehe track_times)
    # Messungen mit einer anderen Zahl von Formel-Anteilen stammen von einer aelteren Formel und passen nicht mehr
    expected_lengths, dropped = {mode: len(gcodeview.DEFAULTS[mode]) for mode in ("a", "b")}, 0
    for context in learn["contexts"].values():
        matching = [observation for observation in context.get("obs", []) if all(len(observation.get(mode, [])) == expected_lengths[mode] for mode in ("a", "b"))]
        dropped += len(context.get("obs", [])) - len(matching); context["obs"] = matching
    if dropped:
        log.warning("Lerngedächtnis: %d Messungen einer älteren Formel verworfen (neu aufbauen mit lernen_neu_aufbauen.py)", dropped)
    # Messungen, die nur aus der ersten Schicht bestehen, gehören seit dem 19.12.2026 in eine eigene Liste (first_factor)
    moved = 0
    for context in learn["contexts"].values():
        first_layer_observations = [observation for observation in context.get("obs", []) if observation.get("n") == 1 and observation.get("n2", 1) == 1 and observation.get("b")]
        if first_layer_observations:
            context["obs"] = [observation for observation in context["obs"] if not (observation.get("n") == 1 and observation.get("n2", 1) == 1)]
            context.setdefault("first", []).extend({"t": observation.get("t", 0), "job": observation.get("job"), "y": observation["y"], "b": observation["b"]} for observation in first_layer_observations)
            del context["first"][:-FIRST_LAYER_KEEP]; moved += len(first_layer_observations)
    if moved:
        learn["dirty"] = True
        log.info("Lerngedächtnis: %d Messungen der ersten Schicht in die getrennte Liste verschoben", moved)
    layer_count = sum(len(context["obs"]) for context in learn["contexts"].values())
    log.info("Lerngedächtnis geladen: %d Schichten aus %d Bedingungen", layer_count, len(learn["contexts"]))


def learn_saver():
    while True:
        time.sleep(15)
        with lock:
            if not learn["dirty"]:
                continue
            serialized = json.dumps({"version": 1, "types": gcodeview.TYPES, "contexts": learn["contexts"], "changes": learn.get("changes")})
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
    return [(observation["y"], observation[mode]) for observation in (learn["contexts"].get(key) or {}).get("obs", [])]


def describe_change(mode, weights_before, weights_after, features, speed):
    """Kurztext fuers Log: welche Gewichte sich merklich geaendert haben (Wirkung auf eine Schicht wie diese)."""
    term_names = gcodeview.TYPES + [("Zuschlag je Ecke" if mode == "a" else "Eckentempo"), "Zeit je Bahnanfang", "Beschleunigung"]
    effects = sorted(((abs((weights_after[index] - weights_before[index]) * features[index]) / speed, index) for index in range(len(weights_before))), reverse=True)
    changes = [f'{term_names[index]} {weights_before[index]:.4g}→{weights_after[index]:.4g}' for effect, index in effects[:2] if effect >= 0.05]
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
            log.info("Schicht %s gestört (%s): wird nicht gelernt", print_state["layer_num"], cause)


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
FIRST_LAYER_PRIOR_S, FIRST_LAYER_KEEP = 60.0, 20       # Sekunden, die wie Messungen mit Faktor 1 wirken; so viele erste Schichten merken


def first_layer_factor_for(key, weights):
    """Faktor auf die berechnete Zeit der ersten Schicht für diese Druckbedingung (1,0 ohne Erfahrung)."""
    rows = (learn["contexts"].get(key) or {}).get("first") or []
    seconds_measured = sum(row["y"] for row in rows)
    seconds_calculated = sum(gcodeview.predict(row["b"], weights) for row in rows)
    return min(1.2, max(0.85, (seconds_measured + FIRST_LAYER_PRIOR_S) / (seconds_calculated + FIRST_LAYER_PRIOR_S)))


def level_of(printer):
    seconds_actual, seconds_predicted = printer.get("lvl") or (0.0, 0.0)
    return min(1.25, max(0.8, (seconds_actual + LEVEL_PRIOR) / (seconds_predicted + LEVEL_PRIOR)))


def track_layer(serial, printer):
    """Merkt sich, wann die aktuelle Schicht begonnen hat. Nach jeder abgeschlossenen Schicht wird die gemessene
    Dauer ins Lerngedaechtnis geschrieben und die Gewichte der Zeitberechnung (Linienarten, Ecken, Bahnanfaenge)
    werden an alle Schichten angepasst, die unter denselben Bedingungen gemessen wurden - auch aus frueheren
    Drucken. Getrennt fuer beide Rechenverfahren. Aufruf unter lock."""
    layer_number, previous_layer = printer["print"].get("layer_num"), printer.get("layer_seen")
    if layer_number == previous_layer:
        return
    now = time.time()
    # Der Drucker meldet etwa einmal je Sekunde. Dauert eine Schicht kürzer (z. B. bei Teilen mit versetzten Schichthöhen,
    # wo jede zweite Schicht nur ein paar Bahnen hat), sieht man ihre Nummer nie: Die Meldung springt von 3 auf 5.
    # Dann sind die Schichten previous_layer bis layer_number-1 zusammen fertig geworden und werden zusammen gemessen.
    if isinstance(layer_number, int) and isinstance(previous_layer, int) and previous_layer < layer_number <= previous_layer + 6:
        layer_started_at, model = printer.get("layer_start"), printer.get("gmodel")
        last_finished_layer = layer_number - 1
        if layer_started_at and model and 1 <= previous_layer and last_finished_layer <= len(model["meta"]):
            layer_meta = model["meta"][previous_layer - 1]
            if last_finished_layer > previous_layer:
                merged_layers = model["meta"][previous_layer - 1:last_finished_layer]
                layer_meta = {"Ta": [sum(column) for column in zip(*(layer["Ta"] for layer in merged_layers))],
                              "Tb": [sum(column) for column in zip(*(layer["Tb"] for layer in merged_layers))],
                              "As": sum(layer["As"] for layer in merged_layers), "Bd": sum(layer["Bd"] for layer in merged_layers),
                              "P": sum(layer["P"] for layer in merged_layers),
                              "Ba": sum(layer.get("Ba", 0.0) for layer in merged_layers)}
            speed = (printer["print"].get("spd_mag") or 100) / 100
            # Reine Druckzeit: ohne die Zeit, in der der Drucker in dieser Schicht z. B. die Düse gewechselt hat.
            held_seconds = printer.get("hold_sum", 0.0)
            hold_spans_layer_change = bool(printer.get("hold_since")) and printer["hold_since"] < now - 0.5      # Wechsel läuft über die Schichtgrenze
            actual = max(0.1, now - layer_started_at - held_seconds)
            seconds_at_full_speed = actual * speed                      # auf 100 % Tempo umgerechnet
            key, label = context_of(serial, printer)
            weights = printer.setdefault("w", {weight_mode: list(default_weights) for weight_mode, default_weights in gcodeview.DEFAULTS.items()})
            features = {mode: gcodeview.features(layer_meta, mode) for mode in ("a", "b")}
            level_before = level_of(printer)
            predicted_b_without_level = gcodeview.predict(features["b"], weights["b"])      # gerechnete Zeit mit den Faktoren, ohne Niveau
            is_first_layer = previous_layer == 1 and last_finished_layer == 1            # die erste Schicht allein: wird getrennt behandelt
            first_layer_factor = first_layer_factor_for(key, weights["b"]) if is_first_layer else 1.0
            entry = {"n": previous_layer, "actual": round(actual, 1), "speed": speed, "lv0": round(level_before, 4)}
            if is_first_layer:
                entry["first_layer_factor"] = round(first_layer_factor, 4)
            for mode in ("a", "b"):
                entry["p" + mode] = round(gcodeview.predict(features[mode], weights[mode]) * (level_before * first_layer_factor if mode == "b" else 1.0) / speed, 2)   # so wurde geschaetzt
                entry["d" + mode] = round(gcodeview.predict(features[mode], gcodeview.DEFAULTS[mode]) / speed, 2)   # mit Werkswerten
                entry["w" + mode + "0"] = list(weights[mode])
            ratio = seconds_at_full_speed / max(gcodeview.predict(features["b"], gcodeview.DEFAULTS["b"]), 0.01)
            speed_level = printer["print"].get("spd_lvl")
            why = disturbance = ""
            if hold_spans_layer_change:
                disturbance = why = f'{printer.get("hold_cause") or "Unterbrechung"} lief über den Schichtwechsel, nicht eingerechnet'
            elif printer.get("disturb") or printer.get("skip_busy"):
                disturbance = why = f'Unterbrechung in dieser Schicht ({printer.get("disturb") or "Bauteil übersprungen"}), nicht eingerechnet'
            elif printer["print"].get("gcode_state") != "RUNNING" or (actual >= 5 and not 0.4 <= ratio <= 2.5):
                disturbance = why = "Ausreißer (z. B. Pause), nicht eingerechnet"
            bundle = printer.get("bundle")
            if disturbance or (bundle and (bundle["last"] != previous_layer - 1 or bundle["lvl"] != speed_level or bundle["key"] != key)):
                bundle = printer["bundle"] = None             # Buendel muss aus direkt aufeinanderfolgenden, ungestoerten Schichten bestehen
            if not disturbance and is_first_layer:
                # Erste Schicht: eigener Faktor, kein Niveau, kein Bündel (siehe first_layer_factor_for)
                context = learn["contexts"].setdefault(key, {"label": label, "obs": []})
                context["label"] = label
                context.setdefault("first", []).append({"t": int(now), "job": printer.get("model_key"), "y": round(seconds_at_full_speed, 2),
                                                    "b": [round(value, 3) for value in features["b"]]})
                del context["first"][:-FIRST_LAYER_KEEP]
                learn["dirty"] = True
                bundle = printer["bundle"] = None
                why = (f'erste Schicht: wird getrennt gelernt (eigener Faktor jetzt {first_layer_factor_for(key, weights["b"]):.3f}), '
                       'zählt nicht fürs Niveau').replace(".", ",")
            elif not disturbance:
                # Niveau nachfuehren: aeltere Schichten verblassen, diese kommt dazu
                seconds_actual, seconds_predicted = printer.get("lvl") or (0.0, 0.0)
                fade = math.exp(-seconds_at_full_speed / LEVEL_MEMORY)
                printer["lvl"] = (seconds_actual * fade + seconds_at_full_speed, seconds_predicted * fade + predicted_b_without_level)
                if not bundle:
                    bundle = printer["bundle"] = {"n0": previous_layer, "act": 0.0, "y": 0.0, "a": [0.0] * len(features["a"]), "b": [0.0] * len(features["b"]),
                                       "k": 0, "lvl": speed_level, "key": key}
                bundle["last"] = last_finished_layer; bundle["k"] += last_finished_layer - previous_layer + 1; bundle["act"] += actual; bundle["y"] += seconds_at_full_speed
                for mode in ("a", "b"):
                    bundle[mode] = [summed + value for summed, value in zip(bundle[mode], features[mode])]
                if bundle["act"] >= BUNDLE_MIN:
                    context = learn["contexts"].setdefault(key, {"label": label, "obs": []})
                    context["label"] = label
                    context["obs"].append({"t": int(now), "job": printer.get("model_key"), "n": bundle["n0"], "n2": last_finished_layer, "y": round(bundle["y"], 2),
                                       "a": [round(value, 3) for value in bundle["a"]], "b": [round(value, 3) for value in bundle["b"]]})
                    del context["obs"][:-MAX_OBS]
                    learn["dirty"] = True
                    for mode in ("a", "b"):
                        weights[mode] = gcodeview.fit(context_rows(key, mode), mode)
                    entry["bundle"] = {"k": bundle["k"], "n0": bundle["n0"], "act": round(bundle["act"], 1),
                                       "pred": round(gcodeview.predict(bundle["b"], entry["wb0"]) / speed, 1)}
                    printer["bundle"] = None
                else:
                    why = (f'Schicht ist kurz ({actual:.0f} s) und wird mit den nächsten zusammen gemessen '
                           f'(bisher {bundle["k"]} Schichten, {bundle["act"]:.0f} von {BUNDLE_MIN:.0f} s)')
            for mode in ("a", "b"):
                entry["w" + mode + "1"] = list(weights[mode])
            entry["lv1"] = round(level_of(printer), 4)
            entry["why"] = why; entry["used"] = len((learn["contexts"].get(key) or {}).get("obs", []))
            # Zeitleiste fuers Nachrechnen: jede Schicht, auch gestoerte (mit Grund)
            archive_layer(printer, {"n": previous_layer, "t": int(now), "actual": round(actual, 2), "speed": speed,
                              "lvl": speed_level, "why": disturbance, **({"held": round(held_seconds, 1)} if held_seconds else {}),
                              **({"n2": last_finished_layer} if last_finished_layer > previous_layer else {})})
            if held_seconds:
                entry["held"] = round(held_seconds, 1)
                log.info("Schicht %d: %.0f s Unterbrechung abgezogen (reine Druckzeit %.1f s)", previous_layer, held_seconds, actual)
            printer["last_layer"] = entry
            printer.setdefault("history", []).append(entry)
            del printer["history"][:-300]
            percent_off = lambda seconds: (seconds - actual) / actual * 100
            if entry.get("bundle"):
                bundle_summary = entry["bundle"]
                log_tail = "gelernt aus Bündel Schicht %d–%d (%.1f s echt, %.1f s gerechnet, %+.1f %%); %d Messungen im Gedächtnis; %s" % (
                    bundle_summary["n0"], last_finished_layer, bundle_summary["act"], bundle_summary["pred"], (bundle_summary["pred"] - bundle_summary["act"]) / bundle_summary["act"] * 100, entry["used"],
                    describe_change("b", entry["wb0"], entry["wb1"], features["b"], speed))
            else:
                log_tail = why
            log.info("Schicht %s: echt %.1f s | gerechnet %.1f s (%+.1f %%) | %s", previous_layer if last_finished_layer == previous_layer else f"{previous_layer}–{last_finished_layer}", actual, entry["pb"], percent_off(entry["pb"]), log_tail)
        printer["layer_start"] = now
    else:
        printer["layer_start"] = None            # mitten in einer Schicht eingestiegen: Beginn unbekannt
    printer["layer_seen"] = layer_number
    # neue Schicht: Unterbrechungszeit zählt neu (eine noch laufende Unterbrechung zählt ab jetzt für die neue Schicht)
    printer["hold_sum"] = 0.0
    if printer.get("hold_since"):
        printer["hold_since"] = now
    # neue Schicht: Stoerungsmerker zuruecksetzen, Ausgangslage fuer den Vergleich merken
    printer["disturb"] = None
    printer["_hms0"] = hms_codes(printer["print"]); printer["_lvl0"] = printer["print"].get("spd_lvl")
    track_disturb(printer)                       # falls die Stoerung ueber den Schichtwechsel hinweg anhaelt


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
    speed = (printer["print"].get("spd_mag") or 100) / 100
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
            # Solange der Drucker vorbereitet: Restzeit = Rest der Vorbereitung laut Drucker + eigene Druckzeit. Der Drucker
            # zaehlt von der Gesamtzeit des Slicers herunter (Vorbereitung + Druckzeit); zieht man dessen Druckzeit ab,
            # bleibt der Rest der Vorbereitung. Eine eigene Rechnung fuer die Vorbereitung gibt es nicht.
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
                    new_model = gcodeview.parse_gcode(loaded_gcode_text, skip=skipped_wanted)
                    old_model = json.loads(gzip.decompress(old_blob))
                    if len(new_model["layers"]) != len(old_model["layers"]):
                        raise RuntimeError("Schichtzahl passt nicht")
                    old_model["layers"] = old_model["layers"][:first_changed_index] + new_model["layers"][first_changed_index:]
                    old_model["skipped"] = {"objects": skipped_wanted, "from_layer": first_changed_index + 1}
                    compressed_model = gzip.compress(json.dumps(old_model, separators=(",", ":")).encode(), 5)
                    with lock:
                        printer = printers[serial]
                        if printer.get("model_key") == key:
                            printer["gmodel"] = dict(printer["gmodel"], json_gz=compressed_model,
                                               meta=[{field: layer[field] for field in ("Ta", "Tb", "As", "Bd", "P", "Ba") if field in layer} for layer in old_model["layers"]])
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
                        continue
                log.info("Druckdatei für „%s“ wurde vom Drucker ersetzt (%s -> %s): die neue wird geladen", job, (watch["first"] or ("", ""))[1:], stamp_now[1:])
            with lock:
                printers[serial]["model_status"] = "wird geladen"
            try:
                stamp_before = gcodeview.remote_stamp(ip, code, job)
                gcode_text = gcodeview.fetch_gcode(ip, code, job, gcode_file)
                with lock:
                    printers[serial]["model_status"] = "wird berechnet"
                model = gcodeview.parse_gcode(gcode_text)
                if not model["layers"]:
                    raise RuntimeError("G-Code enthaelt keine Schichten")
                compressed_model = gzip.compress(json.dumps(model, separators=(",", ":")).encode(), 5)
                archive_dir = archive_open(serial, job, key, gcode_text, model)
                with lock:
                    printer = printers[serial]
                    printer.update(gmodel={"json_gz": compressed_model, "layers": len(model["layers"]), "conditions": model["conditions"],
                                     "changes": filament_changes_per_layer(model), "slicer_time_s": model.get("slicer_time_s"), "slicer_total_s": model.get("slicer_total_s"),
                                     "meta": [{field: layer[field] for field in ("Ta", "Tb", "As", "Bd", "P", "Ba") if field in layer} for layer in model["layers"]]},
                             model_key=key, model_status="bereit", last_layer=None, history=[], archive=archive_dir, bundle=None,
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
                log.info("Druckdatei geladen: „%s“, %d Schichten, %d Bahnpunkte | Bedingungen: %s | bisher gelernt: %d Schichten",
                         job, len(model["layers"]), model["points"], label, learned_count)
            except RuntimeError as error:
                log.warning("Druckdatei für „%s“ nicht verfügbar: %s", job, error)
                with lock:
                    printers[serial].update(gmodel=None, model_key=None, model_status=str(error), model_retry=time.time() + 60)
            except Exception as error:           # Aufbereitung darf den Server nie anhalten
                log.exception("G-Code von „%s“ nicht lesbar", job)
                with lock:
                    printers[serial].update(gmodel=None, model_key=None, model_retry=time.time() + 300,
                                            model_status=f"G-Code nicht lesbar ({type(error).__name__})")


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
    weight_count = len(gcodeview.DEFAULTS["a"])
    support = {mode: [round(sum(observation[mode][index] for observation in observations), 1) for index in range(weight_count)] for mode in ("a", "b")}
    counts = [sum(1 for observation in observations if observation["b"][index] >= 1) for index in range(gcodeview.NT)]
    total_layers = sum(len(context["obs"]) for context in learn["contexts"].values())
    return {"label": label, "layers": len(observations), "prints": len({observation.get("job") for observation in observations}), "support": support,
            "count": counts, "all_layers": total_layers, "all_contexts": len(learn["contexts"])}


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
                "types": gcodeview.TYPES, "learn": learn_info(serial, printer),
                "corner": [gcodeview.CF_LO, gcodeview.CF_HI],
                "last_layer": printer.get("last_layer"), "history": (printer.get("history") or [])[-80:],
                # reine Druckzeit in dieser Schicht: ohne die Zeit, in der der Drucker z. B. die Düse gewechselt hat
                "layer_elapsed_s": round(max(0.0, time.time() - printer["layer_start"] - held(printer)), 1) if printer.get("layer_start") else None,
                "hold": printer.get("hold_cause") if printer.get("hold_since") else None,
                "times": public_times(serial, printer),
                "view": {"status": printer.get("model_status", ""), "skipped": printer.get("skipped") or [], "skip_unknown": bool(printer.get("skip_unknown")),
                         "key": (printer.get("model_key") + ("-" + "-".join(map(str, printer["skipped"])) if printer.get("skipped") else "")) if printer.get("model_key") else None,
                          "layers": (printer.get("gmodel") or {}).get("layers")},
                "cam_streaming": active_camera_streams.get(serial, 0) > 0,
            })
    return {"cloud": cloud["status"], "setup_required": not printer_states, "printers": printer_states}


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
            self.timelapse(path[15:], "download=1" in self.path.partition("?")[2])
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

    def timelapse(self, rest, as_download):
        """/api/timelapse/<Seriennummer>                 Liste der Zeitraffer auf dem Speicher des Druckers
           /api/timelapse/<Seriennummer>/thumb/<Name>    Vorschaubild
           /api/timelapse/<Seriennummer>/video/<Name>    Video (mit ?download=1 zum Speichern)"""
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
                self.send_json({"printer": printer_name, "videos": [], "error": "Adresse oder Zugangscode des Druckers fehlt."})
            else:
                self.send_error(404)
            return
        try:
            videos = zeitraffer.list_videos(serial, ip, code)
            if wants_list:
                jobs = zeitraffer.jobs_from_archive(ARCHIVE_DIR)
                self.send_json({"printer": printer_name, "videos": [dict(video, job=zeitraffer.job_at(jobs, video["started"])) for video in videos],
                                "ratio": zeitraffer.aspect_ratio(DATA_DIR, serial, ip, code, videos, log)})
                return
            if len(parts) != 3 or parts[1] not in ("thumb", "video"):
                self.send_error(404); return
            name = urllib.parse.unquote(parts[2])
            video = next((video for video in videos if video["name"] == (name if parts[1] == "video" else name[:-4] + os.path.splitext(video["name"])[1])), None)
            if not video:
                self.send_error(404); return
            if parts[1] == "thumb":
                file_path = zeitraffer.local_file(DATA_DIR, serial, ip, code, zeitraffer.thumbnail_name(video["name"]))
                self.send_file(file_path, "image/jpeg")
            else:
                file_path = zeitraffer.local_file(DATA_DIR, serial, ip, code, video["name"], video["size"])
                self.send_file(file_path, "video/mp4" if video["name"].endswith(".mp4") else "video/x-msvideo", video["name"] if as_download else None)
        except Exception as error:               # Drucker nicht erreichbar, Datei inzwischen geloescht, ...
            log.warning("Zeitraffer von %s nicht abrufbar: %s: %s", printer_name or "Drucker", type(error).__name__, str(error)[:120])
            if wants_list:
                self.send_json({"printer": printer_name, "videos": [], "error": "Der Speicher des Druckers ist gerade nicht erreichbar."})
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
