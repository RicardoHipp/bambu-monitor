"""Schreibt die Lizenzen aller fremden Programmteile, die in der Windows-App stecken, in eine Textdatei.

Aufruf (aus app-bauen.yml, nach dem Bauen):   python lizenzen_sammeln.py <Zieldatei>

Gesammelt wird aus der Python-Umgebung, mit der gebaut wurde: je installiertem Paket Name, Version, Lizenzangabe und
die mitgelieferten Lizenzdateien, dazu die Lizenz von Python selbst. FFmpeg steckt als fertige Bibliothek im Paket
"av" und bringt dort keine eigene Lizenzdatei mit; dafür steht am Anfang ein fester Hinweis.
"""
import importlib.metadata
import os
import sys

LICENSE_FILE_WORDS = ("LICENSE", "LICENCE", "COPYING", "NOTICE", "AUTHORS")
NOT_IN_THE_APP = {"pip", "setuptools", "wheel"}          # nur Werkzeuge der Umgebung, nicht Teil der App
FFMPEG_NOTE = """FFmpeg
======
Das Kamerabild wird mit FFmpeg gelesen (https://ffmpeg.org). FFmpeg steckt als fertig gebaute Bibliothek im
Python-Paket "av" (PyAV) und steht unter der GNU Lesser General Public License, Version 2.1 oder neuer; einzelne
Bestandteile stehen unter der GNU General Public License. Der Quelltext ist unter https://ffmpeg.org/download.html
zu bekommen, die Bauanleitung der mitgelieferten Bibliotheken unter https://github.com/PyAV-Org/pyav-ffmpeg.
Die Texte beider Lizenzen liegen dieser App als LGPL-2.1.txt und GPL-3.0.txt bei.
"""


def read_text(path):
    with open(path, encoding="utf-8", errors="replace") as file:
        return file.read().strip()


def collect():
    sections = [FFMPEG_NOTE]
    python_license = os.path.join(sys.base_prefix, "LICENSE.txt")
    if os.path.isfile(python_license):
        sections.append(f"Python {sys.version.split()[0]}\n" + "=" * 40 + "\n" + read_text(python_license))
    distributions = sorted(importlib.metadata.distributions(), key=lambda distribution: (distribution.metadata["Name"] or "").lower())
    for distribution in distributions:
        name = distribution.metadata["Name"]
        if not name or name.lower() in NOT_IN_THE_APP:
            continue
        stated_license = distribution.metadata.get("License-Expression") or distribution.metadata.get("License") or ""
        if len(stated_license) > 200:                       # manche Pakete tragen hier den ganzen Lizenztext ein
            stated_license = stated_license.splitlines()[0]
        classifiers = [value.split("::")[-1].strip() for value in distribution.metadata.get_all("Classifier") or [] if value.startswith("License ::")]
        lines = [f"{name} {distribution.version}", "=" * 40, "Lizenz: " + (stated_license or ", ".join(classifiers) or "nicht angegeben")]
        homepage = distribution.metadata.get("Home-page") or next((value.split(",", 1)[-1].strip() for value in distribution.metadata.get_all("Project-URL") or []), "")
        if homepage:
            lines.append("Quelle: " + homepage)
        for file in distribution.files or []:
            if any(word in file.name.upper() for word in LICENSE_FILE_WORDS) and ".dist-info" in str(file):
                path = file.locate()
                if os.path.isfile(path):
                    lines += ["", f"--- {file.name} ---", read_text(path)]
        sections.append("\n".join(lines))
    return ("Lizenzen der fremden Programmteile in Bambu Monitor\n\n" + "\n\n\n".join(sections) + "\n"), len(sections) - 1


if __name__ == "__main__":
    text, count = collect()
    with open(sys.argv[1], "w", encoding="utf-8", newline="\r\n") as file:
        file.write(text)
    print(f"{count} Einträge geschrieben nach {sys.argv[1]}")
