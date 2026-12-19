"""Kamerabild des Druckers als Folge von JPEG-Bildern, ohne Zusatzprogramm.

Bambu-Drucker liefern das Bild auf zwei verschiedenen Wegen:

  rtsp     Videostrom (RTSPS, Port 322): X1-Reihe, H2-Reihe, H3C und andere mit "LAN Only Liveview". Der Strom wird mit
           der Bibliothek PyAV (enthält ffmpeg) dekodiert und in Einzelbilder gewandelt.
           Am H3C geprüft (18.12.2026): 1680x1080 H.264, wird auf 1280 Pixel Breite verkleinert.

  tcp6000  Einzelbilder über eine verschlüsselte Verbindung auf Port 6000: P1-Reihe, A1, A1 mini. Der Drucker schickt
           fertige JPEG-Bilder, etwa eines je Sekunde. Nach der öffentlich dokumentierten Beschreibung des Verfahrens
           gebaut; an einem echten Gerät noch NICHT geprüft.

Beide Funktionen sind Generatoren: Sie liefern JPEG-Bilder (bytes), bis die Verbindung endet oder der Aufrufer aufhört.
Bleiben Bilder länger als TIMEOUT Sekunden aus (z. B. weil Bambu Studio die Kamera übernommen hat), enden sie von selbst.
"""
import socket, ssl, struct, time
from fractions import Fraction

TIMEOUT = 15          # s ohne Bild, dann Abbruch
FPS = 8               # höchstens so viele Bilder je Sekunde weitergeben
WIDTH = 1280          # breitere Bilder werden verkleinert

try:
    import av
except ImportError:   # ohne PyAV gibt es nur den Weg über Port 6000 (oder, im Server, ffmpeg als Ersatz)
    av = None


def frames_rtsp(url):
    """JPEG-Bilder aus einem RTSPS-Videostrom."""
    if av is None:
        raise RuntimeError("PyAV fehlt")
    container = av.open(url, options={"rtsp_transport": "tcp", "tls_verify": "0"}, timeout=(10, TIMEOUT))
    try:
        stream = container.streams.video[0]
        encoder, frame_number, last_sent = None, 0, 0.0
        for frame in container.decode(stream):
            now = time.time()
            if now - last_sent < 1 / FPS:
                continue
            last_sent = now
            width = min(WIDTH, frame.width)
            height = int(frame.height * width / frame.width) // 2 * 2
            # Frisches Bild aufbauen: Das dekodierte trägt Eigenschaften des Videostroms (Bildtyp, Zeitstempel), mit
            # denen der JPEG-Kodierer es ablehnt.
            image = av.VideoFrame.from_ndarray(frame.reformat(width=width, height=height, format="yuvj420p").to_ndarray(), format="yuvj420p")
            if encoder is None or encoder.width != width or encoder.height != height:
                encoder = av.CodecContext.create("mjpeg", "w")
                encoder.width, encoder.height, encoder.pix_fmt, encoder.time_base = width, height, "yuvj420p", Fraction(1, FPS)
                encoder.options = {"qmin": "6", "qmax": "6"}
            image.pts, image.time_base = frame_number, Fraction(1, FPS)
            frame_number += 1
            for packet in encoder.encode(image):
                yield bytes(packet)
    finally:
        container.close()


def frames_tcp6000(ip, code, user="bblp"):
    """JPEG-Bilder von Port 6000 (P1/A1). Ablauf: TLS-Verbindung ohne Zertifikatsprüfung (der Drucker hat ein eigenes),
    80 Byte Anmeldung senden (zwei Kennzahlen, dann Benutzer und Zugangscode je 32 Byte), danach kommt je Bild ein
    Kopf von 16 Byte (die ersten 4 Byte: Länge) und das JPEG."""
    tls_context = ssl.create_default_context(); tls_context.check_hostname = False; tls_context.verify_mode = ssl.CERT_NONE
    login = struct.pack("<IIII", 0x40, 0x3000, 0, 0) + user.encode().ljust(32, b"\0") + str(code).encode().ljust(32, b"\0")

    def read_exact(sock, byte_count):
        received = b""
        while len(received) < byte_count:
            chunk = sock.recv(byte_count - len(received))
            if not chunk:
                raise ConnectionError("Verbindung beendet")
            received += chunk
        return received

    with socket.create_connection((ip, 6000), timeout=10) as raw_socket:
        with tls_context.wrap_socket(raw_socket, server_hostname=ip) as sock:
            sock.settimeout(TIMEOUT)
            sock.sendall(login)
            last_sent = 0.0
            while True:
                size = struct.unpack("<I", read_exact(sock, 16)[:4])[0]
                if not 100 < size < 8_000_000:
                    raise ConnectionError(f"unerwartete Bildgröße {size}")
                jpeg = read_exact(sock, size)
                if jpeg[:2] != b"\xff\xd8":
                    raise ConnectionError("kein JPEG empfangen")
                now = time.time()
                if now - last_sent >= 1 / FPS:
                    last_sent = now
                    yield jpeg
