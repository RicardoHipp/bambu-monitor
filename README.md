# Bambu Monitor

Eine Übersichtsseite für Bambu-Lab-Drucker, die ganz im eigenen Netz läuft: Fortschritt, Temperaturen, Lüfter,
Filament, Kamerabild und eine 3D-Ansicht des laufenden Drucks, die mitverfolgt, wo der Drucker gerade ist.

Gedacht ist es in erster Linie für einen kleinen Server im Heimnetz, der dauernd läuft (Raspberry Pi, Mini-PC,
Container): Er zeichnet jeden Druck auf, und die Seite ist von jedem Gerät im Haus aus erreichbar. Wer keinen Server
hat oder es nur ausprobieren will, kann dasselbe als Windows-App benutzen.

Das Programm spricht direkt mit dem Drucker. Das Bambu-Konto wird höchstens einmal gebraucht, um den Zugangscode
des Druckers abzuholen; wer ihn von Hand einträgt, braucht es gar nicht. Der Drucker bleibt dabei ganz normal mit
der Bambu-Cloud verbunden, ein Umstellen auf den LAN-Modus ist nicht nötig.

![Bambu Monitor während eines Drucks: 3D-Ansicht mit Kamerabild, Auftrag, Temperaturen, Filament und Lüfter](bilder/uebersicht.png)

> Dieses Projekt stammt nicht von Bambu Lab und ist mit der Firma nicht verbunden. „Bambu Lab“ und die Namen der
> Drucker sind Marken ihres Inhabers.

## Was es kann

- **Status:** Auftrag, Fortschritt, Schicht, Vorbereitungsschritte, Temperaturen, Lüfter, Tür, Licht
- **Filament:** Fächer mit Farbe, Sorte und Restmenge; bei Druckern mit Düsenwechsler auch Düse und Temperatur je Fach
- **3D-Ansicht:** Der G-Code der Druckdatei als Linien oder als Körper, in den Farben der Spulen oder nach
  Linientyp; die Ansicht läuft mit dem Druck mit, frisch Gedrucktes glüht kurz nach. Wahlweise mit Vorschau des noch
  nicht gedruckten Teils (durchsichtig oder voll, also das fertige Teil)
- **Ansicht „Realistisch“:** dieselben Bahnen mit three.js gezeichnet: Licht der beiden LED-Leisten mit weichen
  Schatten, Kontaktschatten, Oberfläche je Filament (matt, Silk, CF …), Druckplatte nach Plattentyp, dazu ein
  abschaltbarer Kamera-Look mit Tiefenunschärfe
- **Kamerabild:** direkt vom Drucker, klein im Bild oder groß
- **Eigene Zeitrechnung:** Restzeit und Uhrzeit des Druckendes aus einer Bewegungssimulation, die mit jedem Druck
  aus den Meldungen des Druckers (Fortschrittsmarken und Schichtwechsel) dazulernt; nach dem Druck der Vergleich von Vorhersage und Wirklichkeit
- **Archiv:** Jeder Druck wird mit Druckdatei und gemessenen Zeiten abgelegt
- **Zeitraffer:** Videos aus dem internen Speicher und vom Speichermedium des Druckers ansehen und herunterladen
- **Licht schalten:** der einzige Steuerbefehl; alles andere ist reine Anzeige

## Stand

Entwickelt und geprüft an einem **Bambu Lab H3C**. Für andere Modelle (A1, P1, P2S, X1, H2) sind Anpassungen
eingebaut, die nur nach fremdem Quelltext entstanden und an keinem solchen Gerät ausprobiert sind; sie sind im Code
mit `UNGETESTET` markiert. Rückmeldungen dazu sind willkommen, am besten mit einer Diagnosedatei: siehe
[Wenn etwas nicht funktioniert](#wenn-etwas-nicht-funktioniert).

Die Oberfläche und die Kommentare im Code sind auf Deutsch.

## Was der Drucker braucht

- Er muss im selben Netz sein wie der Rechner, auf dem das Programm läuft.
- Für die 3D-Ansicht: nichts weiter bei Druckern mit Dateidienst (geprüft am H3C). Das Programm holt die Druckdatei
  aus dem internen Speicher, dort legt der Drucker jeden Auftrag ab, auch ohne eingesteckten Stick. Bietet ein Drucker
  den Dateidienst nicht an (ob das bei P1 und A1 so ist, ist nicht geprüft), holt das Programm die Datei per FTP vom
  Speichermedium. Dann braucht es einen USB-Stick oder eine SD-Karte im Drucker und die Einstellung, gesendete
  Druckdateien darauf zu speichern; ohne das gibt es Status und Kamera, aber keine 3D-Ansicht.
- Für das Kamerabild bei Modellen mit Videokamera (X1, H2, H3): am Drucker „LAN Only Liveview“ einschalten.
- Die Kamera zeigt ihr Bild immer nur einem Zuschauer. Schaut gerade Bambu Studio oder die Handy-App zu, bleibt das
  Bild hier schwarz.
- Für die Zeitraffer: Bei Druckern mit Dateidienst (geprüft am H3C) zeigt die Seite die Videos aus dem internen
  Speicher und vom Speichermedium, in zwei Reitern „Intern“ und „Extern“. Es ist dann egal, wo der Drucker sie
  ablegt. Bietet ein Drucker den Dateidienst nicht an, sind nur die Videos auf dem Speichermedium erreichbar; ob das
  bei den älteren Modellen (P1, A1) so ist, ist nicht geprüft.

## Installation

Es gibt zwei Wege. Beide zeigen dieselbe Seite und können dasselbe.

| | Server (empfohlen) | Windows-App |
|---|---|---|
| Für wen | wer einen Rechner hat, der dauernd läuft | wer es ausprobieren will oder keinen Server hat |
| Zeichnet Drucke auf | immer | nur solange die App läuft |
| Erreichbar von | jedem Gerät im Heimnetz, im Browser | nur an diesem Rechner |
| Aufwand | etwa zehn Minuten | herunterladen und starten |

### Server unter Linux

Für Debian, Ubuntu und Raspberry Pi OS, mit Python 3.10 oder neuer. Geprüft auf einem frischen Debian 12 und einem
frischen Ubuntu 22.04; auf Raspberry Pi OS ist es nicht ausprobiert.

#### Mit dem Installationsskript

Ein Befehl richtet alles ein: Systempakete, einen eigenen Benutzer für den Dienst, den Quelltext unter
`/opt/bambu-monitor`, die Python-Umgebung und den Dienst. Am Ende nennt das Skript die Adresse der Seite.

Als `root` angemeldet (so ist es auf einem frischen Debian oder in einem Container üblich):

```
wget -qO- https://raw.githubusercontent.com/RicardoHipp/bambu-monitor/main/install.sh | bash
```

Als normaler Benutzer mit `sudo` (Ubuntu, Raspberry Pi OS):

```
wget -qO- https://raw.githubusercontent.com/RicardoHipp/bambu-monitor/main/install.sh | sudo bash
```

Wer ein Skript aus dem Netz nicht ungesehen als `root` ausführen will, lädt es zuerst herunter und liest es:

```
wget https://raw.githubusercontent.com/RicardoHipp/bambu-monitor/main/install.sh
less install.sh
bash install.sh
```

**Aktualisieren:** dasselbe Skript noch einmal ausführen, es liegt auch unter `/opt/bambu-monitor/install.sh`.
Zugang, Gelerntes, Archiv und Protokoll bleiben dabei erhalten.

#### Von Hand

Dieselben Schritte einzeln. Die Befehle als `root` ausführen oder `sudo` davorsetzen.

**1. Voraussetzungen installieren**

```
apt update
apt install -y git python3 python3-venv
```

**2. Einen eigenen Benutzer für den Dienst anlegen und den Quelltext holen**

```
useradd --system --home /opt/bambu-monitor --shell /usr/sbin/nologin bambu
git clone https://github.com/RicardoHipp/bambu-monitor.git /opt/bambu-monitor
```

**3. Python-Umgebung anlegen und die Pakete installieren**

```
python3 -m venv /opt/bambu-monitor/.venv
/opt/bambu-monitor/.venv/bin/python -m pip install paho-mqtt av numpy
chown -R bambu: /opt/bambu-monitor
```

**4. Als Dienst einrichten**, damit der Server beim Hochfahren von selbst startet. Die Datei
`/etc/systemd/system/bambu-monitor.service` mit diesem Inhalt anlegen:

```
[Unit]
Description=Bambu Monitor
After=network-online.target
Wants=network-online.target

[Service]
User=bambu
WorkingDirectory=/opt/bambu-monitor
Environment=BAMBU_HOST=0.0.0.0
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/bambu-monitor/.venv/bin/python /opt/bambu-monitor/server.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

`BAMBU_HOST=0.0.0.0` macht die Seite im Heimnetz erreichbar. Ohne diese Zeile antwortet der Server nur auf dem
Rechner selbst.

**5. Dienst starten**

```
systemctl daemon-reload
systemctl enable --now bambu-monitor
systemctl status bambu-monitor
```

**6. Seite öffnen:** an einem beliebigen Gerät im Heimnetz `http://<Adresse-des-Servers>:8765` aufrufen. Die Adresse
des Servers zeigt `hostname -I`.

**Aktualisieren**

```
runuser -u bambu -- git -C /opt/bambu-monitor pull
systemctl restart bambu-monitor
```

Git läuft dabei als Benutzer `bambu`, weil ihm der Ordner gehört; als `root` verweigert Git die Arbeit darin.

Ein Neustart mitten im Druck unterbricht die Aufzeichnung dieses Drucks kurz; der Druck selbst läuft ungestört weiter.

**Protokoll ansehen:** `journalctl -u bambu-monitor -f` oder die Datei `/opt/bambu-monitor/logs/server.log`.

### Windows-App

Unter [Releases](https://github.com/RicardoHipp/bambu-monitor/releases) die Datei `BambuMonitor.zip` herunterladen,
entpacken und `BambuMonitor.exe` starten. Python muss dafür nicht installiert sein. Die App wird von GitHub aus dem
Quelltext dieses Repositorys gebaut; das Protokoll jedes Baus steht unter „Actions“. Alles Weitere steht in der
beiliegenden `LIESMICH.txt`.

Windows warnt beim ersten Start vor einem unbekannten Herausgeber, weil die App nicht signiert ist: „Weitere
Informationen“ und dann „Trotzdem ausführen“ wählen.

### Aus dem Quelltext unter Windows

Für alle, die am Programm arbeiten wollen. Gebraucht werden [Python](https://www.python.org/downloads/) (3.10 oder
neuer, beim Installieren „Add python.exe to PATH“ ankreuzen) und [Git](https://git-scm.com/download/win).

```
git clone https://github.com/RicardoHipp/bambu-monitor.git
cd bambu-monitor
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
start_server.bat
```

`start_server.bat` startet den Server und öffnet die Seite <http://127.0.0.1:8765> im Browser. `app.py` zeigt
dieselbe Seite in einem eigenen Fenster mit Symbol im Infobereich, `app_bauen.bat` verpackt sie zur Windows-App.

## Einrichten

Beim ersten Aufruf führt die Seite durch die Einrichtung. Zwei Wege:

- **Mit dem Bambu-Konto:** E-Mail-Adresse eintragen, den Code aus der Bestätigungsmail eintragen. Das Programm holt
  damit den Zugangscode des Druckers ab. Ein Passwort wird nicht gebraucht.
- **Von Hand:** IP-Adresse und Zugangscode des Druckers eintragen. Beides steht am Bildschirm des Druckers in den
  Netzwerkeinstellungen. Dieser Weg kommt ganz ohne Bambu-Konto aus.

Die Seite hat keine eigene Anmeldung. Sie ist für das Heimnetz gedacht und gehört nicht offen ins Internet.

**Für Bildschirmfotos und Videos:** Mit `?vorfuehrung` in der Adresse (zum Beispiel
`http://<Adresse-des-Servers>:8765/?vorfuehrung`) steht statt des Druckernamens „Mein Drucker“ da. Der Name enthält
oft die Seriennummer oder Teile davon. Auf der Zeitraffer-Seite steht die Seriennummer zusätzlich in der Adresszeile
des Browsers; die also nicht mit aufnehmen.

## Wenn etwas nicht funktioniert

Das Programm kann eine **Diagnosedatei** erstellen, mit der sich ein Fehler auch ohne Zugriff auf deinen Drucker
nachvollziehen lässt. Das hilft besonders bei anderen Modellen als dem H3C, weil dort noch nichts ausprobiert ist.

**So geht es:** oben rechts auf der Seite auf „Diagnosedatei“ klicken. Der Browser lädt eine ZIP-Datei herunter
(`BambuMonitor-Diagnose-<Datum>-<Uhrzeit>.zip`). In der Windows-App geht es auch über das Symbol im Infobereich:
Rechtsklick, „Diagnosedatei erstellen“.

**Was darin steht:**

- das Protokoll des Programms
- der Zustand, wie ihn die Seite gerade zeigt
- die Rohdaten, die der Drucker meldet
- die Dateiliste vom Speicher des Druckers (damit sich klären lässt, wo dieses Modell die Druckdatei ablegt)
- Version von Programm, Python und Betriebssystem

**Was nicht darin steht:** Seriennummern, Netzadressen, Kontonamen und Zugangsdaten sind durch `***` ersetzt.
Lesbar bleiben die **Namen deiner Druckaufträge**. Wer das nicht möchte, sieht die Datei vor dem Weitergeben durch;
es sind einfache Textdateien.

**Wohin damit:** ein [Issue anlegen](https://github.com/RicardoHipp/bambu-monitor/issues/new), kurz beschreiben, was
nicht geht und welches Druckermodell es ist, und die ZIP-Datei anhängen. Issues sind öffentlich, die angehängte
Datei kann also jeder lesen.

## Wo die Daten liegen

Alles bleibt auf dem eigenen Rechner: im Ordner `data/` (Zugangscode, Anmeldung, Gelerntes), `archive/` (Drucke)
und `logs/`, auf dem Server also unter `/opt/bambu-monitor`. In der Windows-App liegt dasselbe unter
`%LOCALAPPDATA%\BambuMonitor`. Diese Ordner enthalten
Zugangsdaten und gehören nicht in ein öffentliches Repository; die `.gitignore` schließt sie aus.

## Aufbau

| Datei | Aufgabe |
|---|---|
| `server.py` | Webserver, Verbindung zum Drucker, Zeitrechnung, Archiv |
| `details.py` | Deutung der Druckerdaten (Schritte, Lüfter, Filament, Düsen, Modelle) |
| `gcodeview.py` | Druckdatei holen, G-Code in Bahnen zerlegen, Bewegungssimulation |
| `camera.py` | Kamerabild |
| `zeitraffer.py` | Zeitraffer-Videos vom Drucker |
| `dateidienst.py` | Dateizugang des Druckers auf Port 6000 (interner und externer Speicher, nur lesend) |
| `optimieren.py`, `nachrechnen.py`, `lernen_neu_aufbauen.py` | Zeitrechnung an archivierten Drucken prüfen und nachstellen |
| `app.py` | Windows-App |
| `web/index.html` | die Seite |

## Quellen und Dank

Wie der Drucker im eigenen Netz angesprochen wird und was seine Meldungen bedeuten, ist zum großen Teil aus dem
Quelltext anderer Projekte gelernt:

- [Bambu Studio](https://github.com/bambulab/BambuStudio) (AGPL-3.0): Namen der Druckschritte (hier ins Deutsche
  übersetzt), Farben der Linientypen, Zuordnung der Lüfter, Zähler der Düsen
- [ha-bambulab](https://github.com/greghesp/ha-bambulab) (MIT): Erkennung der Modelle, Türfühler, Filamenteinheiten
- [Bambuddy](https://github.com/maziggy/bambuddy) (AGPL-3.0) und [BambuBoard](https://github.com/t0nyz0/BambuBoard) (MIT): Ablageorte
  der Druckdateien auf den verschiedenen Modellen
- [OctoEverywhere](https://github.com/QuinnDamerell/OctoPrint-OctoEverywhere) (AGPL-3.0): Hinweis zur Bauraumtemperatur bei
  Modellen ohne Fühler
- [bambino](https://github.com/vena/bambino) (AGPL-3.0) und
  [open-bamboo-networking](https://github.com/ClusterM/open-bamboo-networking): Beschreibung des Dateidienstes auf Port 6000,
  über den der interne Speicher erreichbar ist. Übernommen ist nur das Wissen über den Ablauf, kein Code.

## Lizenz

[GNU Affero General Public License, Version 3](LICENSE) (AGPL-3.0).
