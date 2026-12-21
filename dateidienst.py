"""Dateidienst des Druckers auf Port 6000: Dateien auflisten und lesen, auch im internen Speicher.

Neuere Bambu-Drucker bieten neben dem FTP-Zugang (Port 990, zeigt nur den USB-Stick bzw. die Speicherkarte) einen
zweiten Dateizugang, den auch Bambu Studio fuer den Reiter "Dateien" benutzt. Er erreicht zusaetzlich den internen
Speicher. Angemeldet wird mit demselben Zugangscode wie bei FTP; Cloud oder LAN-Modus spielen keine Rolle.

Dieses Modul liest nur: Faehigkeiten abfragen, Dateien auflisten, Vorschaubild oder Datei holen. Loeschen und
Hochladen sind bewusst nicht enthalten.

Aufbau der Verbindung (TLS, das Zertifikat des Druckers ist selbst ausgestellt):
- Jeder Rahmen beginnt mit 16 Byte: Laenge der Nutzdaten, Kennung, laufende Nummer, 0 (je 4 Byte, niederwertiges zuerst).
- Anmeldung: Kennung 0x0101013F, Nutzdaten "bblp" und der Zugangscode, je auf 8 Byte mit Nullen aufgefuellt.
- Einrichtung: Kennung 0x0102013F mit einem JSON-Text (mtype 12291); die Antwort muss result 0 tragen.
- Danach Anfragen als JSON {"mtype":12289, "cmdtype":<Befehl>, "sequence":<Nummer>, "req":{...}}. Antworten tragen
  dieselbe Nummer und "result": 0 = fertig, 1 = es folgen weitere Rahmen, sonst Fehler. Binaere Daten haengen nach einer
  Leerzeile ("\\n\\n") am JSON-Text.

Die Befehle stammen aus dem offenen Quelltext von Bambu Studio (PrinterFileSystem). Den Verbindungsaufbau, der dort im
geschlossenen Plugin steckt, haben die Projekte open-bamboo-networking und ha-bambulab nachgebaut; zusammengefasst ist
er in bambino (reference/08_file_service.md). Geprueft am 20.12.2026 an einem H3C. Andere Modelle: UNGETESTET.
"""
import hashlib
import json
import socket
import ssl
import struct

PORT = 6000
MAGIC_LOGIN, MAGIC_CONTROL = 0x0101013F, 0x0102013F
MTYPE_SETUP, MTYPE_REQUEST = 12291, 12289
COMMAND_LIST, COMMAND_MEMBER, COMMAND_DOWNLOAD, COMMAND_ABILITY = 1, 2, 4, 7
RESULT_DONE, RESULT_MORE, RESULT_STORAGE_UNAVAILABLE = 0, 1, 17
MAX_FRAME_BYTES = 8 * 1024 * 1024        # groessere Rahmen gelten als Fehler (der Drucker schickt Stuecke von rund 20 KB)


class ServiceError(OSError):
    """Der Drucker hat die Anfrage abgelehnt oder unerwartet geantwortet. result: Fehlernummer des Druckers, falls bekannt."""

    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = result


class FileService:
    """Eine angemeldete Verbindung. Als Kontext benutzen:  with FileService(ip, code) as service: ..."""

    def __init__(self, ip, code, timeout=20):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False; context.verify_mode = ssl.CERT_NONE       # selbst ausgestelltes Zertifikat, wie bei FTP und MQTT
        self._frame_number = 0
        self._request_number = 0
        self._connection = context.wrap_socket(socket.create_connection((ip, PORT), timeout=min(timeout, 10)))
        self._connection.settimeout(timeout)
        try:
            pad = lambda text: text.encode("utf-8")[:8].ljust(8, b"\0")
            self._send(MAGIC_LOGIN, pad("bblp") + pad(code))
            self._receive()
            setup = {"sequence": 0, "mtype": MTYPE_SETUP, "req": {"t_av": 1, "mtype": MTYPE_REQUEST, "peer_t": 3, "pid": "0a1b2c3d", "ver": "02.03.00.00"}}
            self._send(MAGIC_CONTROL, json.dumps(setup).encode("utf-8"))
            answer = json.loads(self._receive().partition(b"\n\n")[0])
            if answer.get("result") != RESULT_DONE:
                raise ServiceError("Einrichtung der Verbindung abgelehnt", answer.get("result"))
        except ServiceError:
            self.close(); raise
        except (OSError, ValueError) as error:          # Anmeldung abgelehnt: der Drucker schliesst die Verbindung oder antwortet nicht
            self.close()
            raise ServiceError(f"Anmeldung am Dateidienst gescheitert ({type(error).__name__})") from error

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        self.close()

    def close(self):
        try:
            self._connection.close()
        except OSError:
            pass

    def _send(self, magic, payload):
        self._connection.sendall(struct.pack("<IIII", len(payload), magic, self._frame_number, 0) + payload)
        self._frame_number += 1

    def _read_exact(self, count):
        data = bytearray()
        while len(data) < count:
            part = self._connection.recv(min(65536, count - len(data)))
            if not part:
                raise ServiceError("Der Drucker hat die Verbindung geschlossen")
            data += part
        return bytes(data)

    def _receive(self):
        length = struct.unpack("<IIII", self._read_exact(16))[0]
        if length > MAX_FRAME_BYTES:
            raise ServiceError("Unerwartet grosser Rahmen vom Drucker")
        return self._read_exact(length)

    def _replies(self, command, request):
        """Schickt eine Anfrage und liefert nacheinander (Antwort, binaere Daten), bis der Drucker fertig meldet."""
        self._request_number += 1
        message = {"mtype": MTYPE_REQUEST, "cmdtype": command, "sequence": self._request_number, "req": request}
        self._send(MAGIC_CONTROL, json.dumps(message).encode("utf-8"))
        while True:
            head, _, data = self._receive().partition(b"\n\n")
            try:
                answer = json.loads(head)
            except ValueError as error:
                raise ServiceError("Unlesbare Antwort vom Drucker") from error
            if answer.get("sequence") != self._request_number:
                continue                                 # Benachrichtigung, die nicht zu dieser Anfrage gehoert
            result = answer.get("result")
            if result not in (RESULT_DONE, RESULT_MORE):
                raise ServiceError(f"Der Drucker lehnt die Anfrage ab (Fehler {result})", result)
            yield answer.get("reply") or {}, data
            if result == RESULT_DONE:
                return

    def storages(self):
        """Namen der Speicher, die der Drucker kennt, z. B. ["emmc", "udisk"]. "emmc" ist der interne Speicher."""
        for reply, _ in self._replies(COMMAND_ABILITY, {"peer": "studio", "peer_t": 3, "api_version": 3}):
            names = reply.get("storage") if isinstance(reply, dict) else reply
            return [name for name in (names or []) if isinstance(name, str)]
        return []

    def list_files(self, kind, storage=None):
        """Dateien einer Art ("timelapse", "video" oder "model") in einem Speicher: [{"name", "path", "size", "time"}].
        storage: None = externer Speicher (USB-Stick), "internal" = interne Zeitraffer, "emmc" = interne Druckdateien.
        Ist der Speicher nicht vorhanden (z. B. kein Stick eingesteckt), kommt eine leere Liste."""
        request = {"type": kind, "api_version": 2, "notify": "DETAIL"}
        if storage:
            request["storage"] = storage
        files = []
        try:
            for reply, _ in self._replies(COMMAND_LIST, request):
                files.extend(entry for entry in reply.get("file_lists") or [] if isinstance(entry, dict) and entry.get("path"))
        except ServiceError as error:
            if error.result == RESULT_STORAGE_UNAVAILABLE:
                return []
            raise
        return files

    def read_member(self, address):
        """Ein Teil einer Datei, ohne sie ganz zu laden - z. B. "<Pfad>#thumbnail" fuer das Vorschaubild eines Videos."""
        chunks = []
        for reply, data in self._replies(COMMAND_MEMBER, {"paths": [address]}):
            chunks.append(data[:reply.get("size", len(data))])
        content = b"".join(chunks)
        if not content:
            raise ServiceError("Der Drucker hat nichts geliefert")
        return content

    def download(self, path, target):
        """Schreibt die Datei <path> in das geoeffnete Ziel <target> und prueft Laenge und Pruefsumme des Druckers.
        -> Zahl der geschriebenen Bytes."""
        digest, written, total, expected_digest = hashlib.md5(), 0, None, None
        for reply, data in self._replies(COMMAND_DOWNLOAD, {"path": path, "offset": 0}):
            piece = data[:reply.get("size", len(data))]
            target.write(piece); digest.update(piece); written += len(piece)
            total = reply.get("total", total)
            expected_digest = reply.get("file_md5") or expected_digest
        if total is not None and written != total:
            raise ServiceError(f"Datei unvollstaendig: {written} von {total} Bytes")
        if expected_digest and expected_digest.lower() != digest.hexdigest():
            raise ServiceError("Pruefsumme der geladenen Datei stimmt nicht")
        return written
