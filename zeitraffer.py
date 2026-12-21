"""Zeitraffer-Videos vom Speicher des Druckers: auflisten, Vorschaubild und Video holen.

Der Drucker legt sie je nach Einstellung im internen Speicher oder auf dem externen Speicher (USB-Stick, Speicherkarte)
ab, als video_JJJJ-MM-TT_hh-mm-ss_main.mp4. Es gibt zwei Wege dorthin:
- den Dateidienst auf Port 6000 (dateidienst.py): erreicht beide Speicher, liefert Liste, Vorschaubild und Video;
- FTP auf Port 990: zeigt nur den externen Speicher (Ordner /timelapse, Vorschaubilder im Unterordner thumbnail).
Der Dateidienst wird zuerst versucht. Bietet ein Drucker ihn nicht an, bleibt fuer den externen Speicher FTP; der
interne ist dann nicht erreichbar.

Vorschaubilder und Videos werden beim ersten Abruf in data/zeitraffer/<Seriennummer>/ abgelegt und von dort ausgeliefert,
damit Abspielen und Vorspulen nicht jedes Mal den Drucker bemuehen.
"""
import datetime
import os
import re
import ssl
import threading
import time

import dateidienst
import gcodeview

FOLDER = "/timelapse"
VIDEO_NAME = re.compile(r"^[A-Za-z0-9_.\-]{1,120}\.(mp4|avi)$")          # nur einfache Dateinamen, kein Pfad
STARTED_IN_NAME = re.compile(r"(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})")
LIST_KEEP_SECONDS = 20.0            # so lange gilt eine geholte Liste, bevor der Drucker erneut gefragt wird
CACHE_LIMIT_BYTES = 2 * 1024 ** 3   # aelteste Videos im Zwischenspeicher weichen, wenn er groesser wird
MEASURE_LIMIT_BYTES = 200 * 1024 ** 2   # zum Ausmessen des Bildformats wird kein groesseres Video geholt
FORMAT_FILE = "format.json"         # gemerktes Bildformat der Videos dieses Druckers

STORAGES = ("intern", "extern")     # Namen der beiden Speicher, wie die Seite sie benutzt
SERVICE_STORAGE = {"intern": "internal", "extern": None}     # so heissen sie beim Dateidienst (Zeitraffer)
ABILITY_KEEP_SECONDS = 600.0        # so lange gilt, welche Speicher der Drucker ueber den Dateidienst anbietet

_printer_access = threading.Lock()  # immer nur ein Dateizugriff auf den Drucker zugleich
_lists = {}                         # (Seriennummer, Speicher) -> (Zeitpunkt, Liste)
_abilities = {}                     # Seriennummer -> (Zeitpunkt, Liste der Speicher laut Dateidienst oder None ohne Dateidienst)
_measuring = set()                  # Seriennummern, deren Bildformat gerade ausgemessen wird
_prefetching = set()                # (Seriennummer, Speicher), deren Vorschaubilder gerade im Hintergrund geholt werden
PREFETCH_PER_CONNECTION = 12        # so viele Vorschaubilder je Verbindung, dann kommen andere Zugriffe dran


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


def available_storages(serial, ip, code):
    """Welche Speicher von hier erreichbar sind: ["intern", "extern"] mit Dateidienst und internem Speicher, sonst
    ["extern"]. Das Ergebnis wird einige Minuten gemerkt, auch ein Fehlschlag - sonst wartet jede Abfrage erneut."""
    cached = _abilities.get(serial)
    if not cached or time.time() - cached[0] >= ABILITY_KEEP_SECONDS:
        names = None
        with _printer_access:
            try:
                with dateidienst.FileService(ip, code, timeout=8) as service:
                    names = service.storages()
            except OSError:
                names = None                 # kein Dateidienst (aeltere Modelle) oder Drucker nicht erreichbar
        cached = _abilities[serial] = (time.time(), names)
    return ["intern", "extern"] if cached[1] is not None and "emmc" in cached[1] else ["extern"]


def _has_service(serial):
    cached = _abilities.get(serial)
    return bool(cached and cached[1] is not None)


def _list_by_service(ip, code, storage):
    with dateidienst.FileService(ip, code) as service:
        entries = service.list_files("timelapse", SERVICE_STORAGE[storage])
    return [{"name": entry["path"].rsplit("/", 1)[-1], "size": entry.get("size"), "path": entry["path"]} for entry in entries]


def _list_by_ftp(ip, code):
    lines = []
    ftp = _connect(ip, code)
    try:
        ftp.retrlines("LIST " + FOLDER, lines.append)
    finally:
        _close(ftp)
    found = []
    for line in lines:
        parts = line.split(None, 8)
        if len(parts) < 9 or line.startswith("d"):
            continue
        try:
            size = int(parts[4])
        except ValueError:
            size = None
        found.append({"name": parts[8].strip(), "size": size, "path": None})
    return found


def list_videos(serial, ip, code, storage="extern"):
    """Zeitraffer in einem der beiden Speicher, neuestes zuerst: [{"name", "size", "started", "storage", "path"}].
    path ist der Ort der Datei beim Dateidienst, None, wenn die Liste ueber FTP kam. Wirft OSError, wenn der Drucker
    nicht erreichbar ist oder der Speicher von hier nicht gelesen werden kann."""
    if storage not in STORAGES:
        raise ValueError("unbekannter Speicher")
    cached = _lists.get((serial, storage))
    if cached and time.time() - cached[0] < LIST_KEEP_SECONDS:
        return cached[1]
    available = available_storages(serial, ip, code)
    if storage not in available:
        raise OSError("Dieser Speicher ist von hier nicht erreichbar")
    with _printer_access:
        if _has_service(serial):
            try:
                found = _list_by_service(ip, code, storage)
            except OSError:
                if storage != "extern":
                    raise
                found = _list_by_ftp(ip, code)          # der Dateidienst hakt: fuer den externen Speicher bleibt FTP
        else:
            found = _list_by_ftp(ip, code)
    videos = [{"name": entry["name"], "size": entry["size"], "started": started_at(entry["name"]), "storage": storage, "path": entry["path"]}
              for entry in found if VIDEO_NAME.match(entry["name"])]
    videos.sort(key=lambda video: (video["started"] or 0, video["name"]), reverse=True)
    _lists[(serial, storage)] = (time.time(), videos)
    return videos


def _cache_dir(data_dir, serial, storage="extern"):
    """Zwischenspeicher fuer einen Speicher des Druckers. Die Videos des externen Speichers liegen direkt im Ordner der
    Seriennummer (so war es, bevor es den internen gab), die des internen im Unterordner intern - in beiden Speichern
    kann eine Datei gleichen Namens liegen."""
    folder = os.path.join(data_dir, "zeitraffer", re.sub(r"[^A-Za-z0-9]", "", serial))
    return os.path.join(folder, "intern") if storage == "intern" else folder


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


def local_file(data_dir, serial, ip, code, video, thumbnail=False):
    """Pfad des Videos (ein Eintrag aus list_videos) oder seines Vorschaubilds im Zwischenspeicher; holt die Datei beim
    ersten Mal vom Drucker - ueber den Dateidienst, wenn der Eintrag von dort stammt, sonst ueber FTP.
    Wirft OSError/ftplib-Fehler, wenn das Holen scheitert."""
    if not VIDEO_NAME.match(video["name"]):
        raise ValueError("unzulaessiger Dateiname")
    name = thumbnail_name(video["name"]) if thumbnail else video["name"]
    expected_size = None if thumbnail else video.get("size")
    cache_dir = _cache_dir(data_dir, serial, video.get("storage", "extern"))
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, name)
    is_complete = lambda: os.path.isfile(path) and os.path.getsize(path) > 0 and (expected_size is None or os.path.getsize(path) == expected_size)
    if is_complete():
        return path
    partial = path + ".teil"
    with _printer_access:
        if is_complete():
            return path                  # ein anderer Aufruf hat sie inzwischen geholt
        try:
            if video.get("path"):
                with dateidienst.FileService(ip, code, timeout=60) as service, open(partial, "wb") as file:
                    if thumbnail:
                        file.write(service.read_member(video["path"] + "#thumbnail"))
                    else:
                        service.download(video["path"], file)
            else:
                ftp = _connect(ip, code)
                try:
                    with open(partial, "wb") as file:
                        ftp.retrbinary("RETR " + FOLDER + ("/thumbnail/" if thumbnail else "/") + name, file.write, blocksize=262144)
                finally:
                    _close(ftp)
        except Exception:
            try:
                os.remove(partial)
            except OSError:
                pass
            raise
        os.replace(partial, path)
    if not thumbnail:
        _trim_cache(cache_dir, path)
    return path


def prefetch_thumbnails(data_dir, serial, ip, code, videos, log=None):
    """Holt die fehlenden Vorschaubilder einer Liste im Hintergrund, viele je Verbindung. Einzeln geholt braucht jedes
    Bild einen eigenen Verbindungsaufbau, und bei 90 Videos warteten Liste und Videos so lange dahinter.
    Nur fuer Listen vom Dateidienst (Eintraege mit path); ueber FTP bleibt es beim Holen auf Abruf."""
    wanted = [video for video in videos if video.get("path") and VIDEO_NAME.match(video["name"])]
    if not wanted:
        return
    key = (serial, wanted[0].get("storage", "extern"))
    cache_dir = _cache_dir(data_dir, serial, key[1])
    target_of = lambda video: os.path.join(cache_dir, thumbnail_name(video["name"]))
    missing = [video for video in wanted if not (os.path.isfile(target_of(video)) and os.path.getsize(target_of(video)) > 0)]
    if not missing or key in _prefetching:
        return
    _prefetching.add(key)

    def fetch():
        try:
            os.makedirs(cache_dir, exist_ok=True)
            for first in range(0, len(missing), PREFETCH_PER_CONNECTION):
                with _printer_access, dateidienst.FileService(ip, code) as service:
                    for video in missing[first:first + PREFETCH_PER_CONNECTION]:
                        target = target_of(video)
                        if os.path.isfile(target) and os.path.getsize(target) > 0:
                            continue
                        try:
                            content = service.read_member(video["path"] + "#thumbnail")
                        except dateidienst.ServiceError as error:
                            if error.result is None:
                                raise                    # Verbindung gestoert: abbrechen
                            continue                     # dieses Video hat kein Vorschaubild
                        with open(target + ".teil", "wb") as file:
                            file.write(content)
                        os.replace(target + ".teil", target)
        except Exception as error:               # Drucker nicht erreichbar ...
            if log:
                log.warning("Zeitraffer: Vorschaubilder nicht vollstaendig geholt: %s: %s", type(error).__name__, str(error)[:120])
        finally:
            _prefetching.discard(key)

    threading.Thread(target=fetch, daemon=True).start()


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
    os.makedirs(os.path.dirname(format_path), exist_ok=True)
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
            video_path = local_file(data_dir, serial, ip, code, smallest)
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
