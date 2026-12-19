#!/usr/bin/env bash
# Bambu Monitor auf einem Linux-Server einrichten oder aktualisieren (Debian, Ubuntu, Raspberry Pi OS).
#
#   Aufruf als root:   bash install.sh
#   oder in einem Zug: wget -qO- https://raw.githubusercontent.com/RicardoHipp/bambu-monitor/main/install.sh | bash
#                      (wget, weil ein frisches Debian weder curl noch sudo mitbringt)
#
# Was das Skript tut:
#   1. Systempakete installieren (git, python3, python3-venv)
#   2. den Benutzer "bambu" anlegen, unter dem der Dienst läuft
#   3. den Quelltext nach /opt/bambu-monitor holen - oder ihn dort aktualisieren, wenn er schon liegt
#   4. die Python-Umgebung anlegen und die Pakete installieren
#   5. den Dienst "bambu-monitor" einrichten und (neu) starten
# Ein zweiter Aufruf aktualisiert eine vorhandene Installation. Zugang, Gelerntes, Archiv und Protokoll
# (data/, archive/, logs/) bleiben dabei unberührt.
#
# Einstellbar über Umgebungsvariablen:
#   BAMBU_MONITOR_QUELLE   woher der Quelltext kommt (Standard: das Repository auf GitHub)
#   BAMBU_MONITOR_ORDNER   wohin installiert wird     (Standard: /opt/bambu-monitor)
#   BAMBU_MONITOR_PORT     nur für die Ausgabe am Ende (Standard: 8765, der Port des Servers)
set -euo pipefail

SOURCE="${BAMBU_MONITOR_QUELLE:-https://github.com/RicardoHipp/bambu-monitor.git}"
INSTALL_DIR="${BAMBU_MONITOR_ORDNER:-/opt/bambu-monitor}"
PORT="${BAMBU_MONITOR_PORT:-8765}"
SERVICE_USER="bambu"
SERVICE_NAME="bambu-monitor"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

step() { printf '\n==> %s\n' "$1"; }
fail() { printf '\nFEHLER: %s\n' "$1" >&2; exit 1; }

# ---- Voraussetzungen: nichts Halbes installieren, wenn das System nicht passt
[ "$(id -u)" -eq 0 ] || fail "Bitte als root ausführen (zum Beispiel mit sudo davor)."
command -v apt-get >/dev/null 2>&1 || fail "Dieses Skript ist für Debian, Ubuntu und Raspberry Pi OS (apt). Für andere Systeme steht die Anleitung von Hand in der README."
command -v systemctl >/dev/null 2>&1 || fail "systemd fehlt. Ohne systemd lässt sich der Dienst nicht einrichten; siehe die Anleitung von Hand in der README."

step "Systempakete installieren"
export DEBIAN_FRONTEND=noninteractive
export LC_ALL=C.UTF-8          # frische Container haben oft keine Sprache eingerichtet; das erspart die Warnungen der Paketverwaltung
apt-get update -qq \
  || fail "Die Paketverwaltung kann ihre Listen nicht laden (Meldung direkt darüber). Bei einer Version, die der Hersteller nicht mehr pflegt, gibt es die Paketquellen nicht mehr; sonst die Netzverbindung prüfen."
apt-get install -y -qq git python3 python3-venv ca-certificates >/dev/null \
  || fail "Die Systempakete ließen sich nicht installieren (Meldung direkt darüber)."
# Geprüft mit Python 3.10 (Ubuntu 22.04), 3.11 (Debian 12) und 3.13; älteres ist nicht ausprobiert.
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
  || fail "Python $(python3 -c 'import platform; print(platform.python_version())') ist zu alt, gebraucht wird 3.10 oder neuer."

step "Benutzer \"${SERVICE_USER}\" für den Dienst"
if id "${SERVICE_USER}" >/dev/null 2>&1; then
  echo "ist vorhanden"
else
  useradd --system --home "${INSTALL_DIR}" --shell /usr/sbin/nologin "${SERVICE_USER}"
  echo "angelegt"
fi

# Git-Befehle im Installationsordner laufen als Dienstbenutzer, dem der Ordner gehört
as_service_user() { runuser -u "${SERVICE_USER}" -- "$@"; }

if [ -d "${INSTALL_DIR}/.git" ]; then
  step "Quelltext aktualisieren (${INSTALL_DIR})"
  chown -R "${SERVICE_USER}:" "${INSTALL_DIR}"
  before="$(as_service_user git -C "${INSTALL_DIR}" rev-parse --short HEAD)"
  as_service_user git -C "${INSTALL_DIR}" pull --ff-only --quiet \
    || fail "Aktualisieren nicht möglich, die Meldung von Git steht direkt darüber. Häufige Gründe: keine Verbindung zur Quelle, oder Dateien in ${INSTALL_DIR} wurden von Hand geändert (zeigt: runuser -u ${SERVICE_USER} -- git -C ${INSTALL_DIR} status)."
  after="$(as_service_user git -C "${INSTALL_DIR}" rev-parse --short HEAD)"
  if [ "${before}" = "${after}" ]; then echo "ist bereits aktuell (${after})"; else echo "von ${before} auf ${after}"; fi
elif [ -e "${INSTALL_DIR}" ] && [ -n "$(ls -A "${INSTALL_DIR}" 2>/dev/null)" ]; then
  fail "${INSTALL_DIR} gibt es schon, es ist aber keine Installation dieses Skripts. Anderen Ordner wählen mit BAMBU_MONITOR_ORDNER=/pfad."
else
  step "Quelltext holen (${INSTALL_DIR})"
  git clone --quiet "${SOURCE}" "${INSTALL_DIR}"
  chown -R "${SERVICE_USER}:" "${INSTALL_DIR}"
  echo "Stand $(as_service_user git -C "${INSTALL_DIR}" rev-parse --short HEAD)"
fi

step "Python-Umgebung und Pakete"
[ -x "${INSTALL_DIR}/.venv/bin/python" ] || as_service_user python3 -m venv "${INSTALL_DIR}/.venv"
as_service_user "${INSTALL_DIR}/.venv/bin/python" -m pip install --quiet --no-cache-dir --disable-pip-version-check --upgrade paho-mqtt av numpy
as_service_user "${INSTALL_DIR}/.venv/bin/python" -c 'import paho.mqtt.client, av, numpy; print("paho-mqtt, av", av.__version__, "und numpy", numpy.__version__, "sind da")'

step "Dienst einrichten"
cat > "${SERVICE_FILE}" <<EOF
[Unit]
Description=Bambu Monitor
After=network-online.target
Wants=network-online.target

[Service]
User=${SERVICE_USER}
WorkingDirectory=${INSTALL_DIR}
Environment=BAMBU_HOST=0.0.0.0
Environment=PYTHONUNBUFFERED=1
ExecStart=${INSTALL_DIR}/.venv/bin/python ${INSTALL_DIR}/server.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --quiet "${SERVICE_NAME}"
# Erst anhalten und nachsehen, ob der Port dann frei ist. Hält ihn ein anderes Programm, könnte der Dienst nicht
# starten - und die Prüfung unten würde trotzdem eine Antwort bekommen, nämlich von dem anderen Programm.
systemctl stop "${SERVICE_NAME}" 2>/dev/null || true
port_answers() { python3 -c "import socket; socket.create_connection(('127.0.0.1', ${PORT}), timeout=2).close()" >/dev/null 2>&1; }
if port_answers; then
  fail "Port ${PORT} ist schon belegt, von einem anderen Programm als diesem Dienst. Welches, zeigt: ss -ltnp | grep ${PORT}. Dieses Programm beenden und das Skript noch einmal ausführen."
fi
systemctl start "${SERVICE_NAME}"

# Warten, bis die Seite antwortet (höchstens 30 Sekunden) - erst dann gilt die Installation als gelungen
answered=""
for _ in $(seq 1 30); do
  if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${PORT}/', timeout=2)" >/dev/null 2>&1; then answered="ja"; break; fi
  sleep 1
done
[ -n "${answered}" ] || fail "Die Seite antwortet nicht auf Port ${PORT}. Das Protokoll zeigt den Grund: journalctl -u ${SERVICE_NAME} -n 50"
[ "$(systemctl is-active "${SERVICE_NAME}")" = "active" ] || fail "Der Dienst ist nach dem Start wieder ausgefallen. Das Protokoll zeigt den Grund: journalctl -u ${SERVICE_NAME} -n 50"

address="$(hostname -I 2>/dev/null | awk '{print $1}')"
printf '\nFertig. Bambu Monitor läuft als Dienst "%s".\n' "${SERVICE_NAME}"
printf '  Seite öffnen:    http://%s:%s\n' "${address:-<Adresse-dieses-Rechners>}" "${PORT}"
printf '  Protokoll:       journalctl -u %s -f\n' "${SERVICE_NAME}"
printf '  Aktualisieren:   dieses Skript noch einmal ausführen\n'
