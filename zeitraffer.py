"""Zeitraffer-Videos vom Speicher des Druckers: auflisten, Vorschaubild und Video holen.

Der Drucker legt sie im Ordner /timelapse ab (video_JJJJ-MM-TT_hh-mm-ss_main.mp4, Vorschaubild daneben im Unterordner
thumbnail). Erreichbar ist nur der Speicher, den der Dateizugang des Druckers zeigt - beim H3C der USB-Stick. Videos aus
dem internen Speicher tauchen hier nicht auf.

Vorschaubilder und Videos werden beim ersten Abruf in data/zeitraffer/<Seriennummer>/ abgelegt und von dort ausgeliefert,
damit Abspielen und Vorspulen nicht jedes Mal den Drucker bemuehen.
"""
import datetime
import os
import re
import ssl
import threading
import time

import gcodeview

FOLDER = "/timelapse"
VIDEO_NAME = re.compile(r"^[A-Za-z0-9_.\-]{1,120}\.(mp4|avi)$")          # nur einfache Dateinamen, kein Pfad
STARTED_IN_NAME = re.compile(r"(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})")
LIST_KEEP_SECONDS = 20.0            # so lange gilt eine geholte Liste, bevor der Drucker erneut gefragt wird
CACHE_LIMIT_BYTES = 2 * 1024 ** 3   # aelteste Videos im Zwischenspeicher weichen, wenn er groesser wird
MEASURE_LIMIT_BYTES = 200 * 1024 ** 2   # zum Ausmessen des Bildformats wird kein groesseres Video geholt
FORMAT_FILE = "format.json"         # gemerktes Bildformat der Videos dieses Druckers

_printer_access = threading.Lock()  # immer nur ein Dateizugriff auf den Drucker zugleich
_lists = {}                         # Seriennummer -> (Zeitpunkt, Liste)
_measuring = set()                  # Seriennummern, deren Bildformat gerade ausgemessen wird


def _connect(ip, code):
    context = ssl.create_default_context(); context.check_hostname = False; context.verify_mode = ssl.CERT_NONE
    ftp = gcodeview.ImplicitFTPS(context=context)
    ftp.connect(ip, 990, timeout=20); ftp.login("bblp", code); ftp.prot_p()
    return ftp


def _close(ftp):
    try:
        ftp.close()
    except Exception:
        pass


def thumbnail_name(video_name):
    return video_name.rsplit(".", 1)[0] + ".jpg"


def started_at(video_name):
    """Beginn der Aufnahme aus dem Dateinamen (Ortszeit des Druckers) als Sekunden seit 1970, sonst None."""
    match = STARTED_IN_NAME.search(video_name)
    if not match:
        return None
    try:
        return datetime.datetime(*(int(part) for part in match.groups())).timestamp()
    except ValueError:
        return None


def list_videos(serial, ip, code):
    """Videos im Zeitraffer-Ordner, neuestes zuerst: [{"name", "size", "started"}]. Wirft OSError/ftplib-Fehler,
    wenn der Drucker nicht erreichbar ist."""
    cached = _lists.get(serial)
    if cached and time.time() - cached[0] < LIST_KEEP_SECONDS:
        return cached[1]
    lines = []
    with _printer_access:
        ftp = _connect(ip, code)
        try:
            ftp.retrlines("LIST " + FOLDER, lines.append)
        finally:
            _close(ftp)
    videos = []
    for line in lines:
        parts = line.split(None, 8)
        if len(parts) < 9 or line.startswith("d"):
            continue
        name = parts[8].strip()
        if not VIDEO_NAME.match(name):
            continue
        try:
            size = int(parts[4])
        except ValueError:
            size = None
        videos.append({"name": name, "size": size, "started": started_at(name)})
    videos.sort(key=lambda video: (video["started"] or 0, video["name"]), reverse=True)
    _lists[serial] = (time.time(), videos)
    return videos


def _cache_dir(data_dir, serial):
    return os.path.join(data_dir, "zeitraffer", re.sub(r"[^A-Za-z0-9]", "", serial))


def _trim_cache(cache_dir, keep_path):
    try:
        files = [os.path.join(cache_dir, name) for name in os.listdir(cache_dir) if not name.endswith((".jpg", ".teil", ".json"))]
        files = sorted(((os.path.getmtime(path), os.path.getsize(path), path) for path in files))
        total = sum(size for _, size, _ in files)
        for _, size, path in files:
            if total <= CACHE_LIMIT_BYTES:
                break
            if path != keep_path:
                os.remove(path); total -= size
    except OSError:
        pass


def local_file(data_dir, serial, ip, code, name, expected_size=None):
    """Pfad der Datei `name` (Video oder Vorschaubild) im Zwischenspeicher; holt sie beim ersten Mal vom Drucker.
    Vorschaubilder liegen im Unterordner thumbnail. Wirft OSError/ftplib-Fehler, wenn das Holen scheitert."""
    is_thumbnail = name.endswith(".jpg")
    if not (VIDEO_NAME.match(name) or (is_thumbnail and VIDEO_NAME.match(name[:-4] + ".mp4"))):
        raise ValueError("unzulaessiger Dateiname")
    cache_dir = _cache_dir(data_dir, serial)
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, name)
    if os.path.isfile(path) and (expected_size is None or os.path.getsize(path) == expected_size):
        return path
    remote = FOLDER + ("/thumbnail/" if is_thumbnail else "/") + name
    partial = path + ".teil"
    with _printer_access:
        if os.path.isfile(path) and (expected_size is None or os.path.getsize(path) == expected_size):
            return path                  # ein anderer Aufruf hat sie inzwischen geholt
        ftp = _connect(ip, code)
        try:
            with open(partial, "wb") as file:
                ftp.retrbinary("RETR " + remote, file.write, blocksize=262144)
        except Exception:
            try:
                os.remove(partial)
            except OSError:
                pass
            raise
        finally:
            _close(ftp)
        os.replace(partial, path)
    if not is_thumbnail:
        _trim_cache(cache_dir, path)
    return path


def jobs_from_archive(archive_dir):
    """Druckzeiten aller archivierten Drucke: [(Druckbeginn, Ende, Auftragsname)], um ein Video seinem Druck zuzuordnen."""
    import json
    jobs = []
    try:
        folders = os.listdir(archive_dir)
    except OSError:
        return jobs
    for folder in folders:
        try:
            with open(os.path.join(archive_dir, folder, "zeiten.json"), encoding="utf-8") as file:
                times = json.load(file)
        except (OSError, ValueError):
            continue
        begin = times.get("printing_started") or times.get("job_started")
        if begin and times.get("job"):
            jobs.append((begin, times.get("finished") or begin + 86400, times["job"]))
    return jobs


def job_at(jobs, started):
    """Name des Drucks, in dessen Druckzeit die Aufnahme begann (zwei Minuten Spielraum davor), sonst None."""
    if not started:
        return None
    matching = [job for job in jobs if job[0] - 120 <= started <= job[1]]
    return max(matching, key=lambda job: job[0])[2] if matching else None


def aspect_ratio(data_dir, serial, ip, code, videos, log=None):
    """Seitenverhältnis (Breite durch Höhe) der Zeitraffer dieses Druckers, oder None, solange es nicht bekannt ist.

    Der Drucker liefert die Vorschaubilder quadratisch und seitlich gestaucht; die Seite braucht das wahre Format, um
    sie richtig zu zeigen. Es wird ein einziges Mal gemessen - am kleinsten Video, im Hintergrund - und dann gemerkt
    (data/zeitraffer/<Seriennummer>/format.json). Alle Videos eines Druckers stammen aus derselben Kamera."""
    import json
    format_path = os.path.join(_cache_dir(data_dir, serial), FORMAT_FILE)
    try:
        with open(format_path, encoding="utf-8") as file:
            stored = json.load(file)
        if stored.get("width") and stored.get("height"):
            return round(stored["width"] / stored["height"], 4)
    except (OSError, ValueError):
        pass
    measurable = [video for video in videos if video.get("size") and video["size"] <= MEASURE_LIMIT_BYTES]
    if not measurable or serial in _measuring:
        return None
    smallest = min(measurable, key=lambda video: video["size"])
    _measuring.add(serial)

    def measure():
        try:
            import av
            video_path = local_file(data_dir, serial, ip, code, smallest["name"], smallest["size"])
            with av.open(video_path) as container:
                codec = container.streams.video[0].codec_context
                width, height = codec.width, codec.height
            if width and height:
                with open(format_path, "w", encoding="utf-8") as file:
                    json.dump({"width": width, "height": height, "measured_on": smallest["name"]}, file)
                if log:
                    log.info("Zeitraffer: Bildformat %d x %d gemessen an %s", width, height, smallest["name"])
        except Exception as error:               # Drucker nicht erreichbar, Datei unlesbar, av fehlt ...
            if log:
                log.warning("Zeitraffer: Bildformat nicht messbar: %s: %s", type(error).__name__, str(error)[:120])
        finally:
            _measuring.discard(serial)

    threading.Thread(target=measure, daemon=True).start()
    return None
