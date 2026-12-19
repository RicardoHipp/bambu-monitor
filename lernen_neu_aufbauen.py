"""Lerngedaechtnis (data/learning.json) aus dem Druck-Archiv neu aufbauen.

Noetig, wenn sich die Zeitformel aendert (z. B. ein neuer Anteil dazukommt): Die gespeicherten Messungen enthalten
die Anteile jeder Schicht nach der alten Formel und passen dann nicht mehr. Das Archiv enthaelt dagegen den G-Code
und die gemessenen Schichtzeiten, daraus laesst sich alles neu berechnen.

Aufruf (Server vorher beenden, sonst ueberschreibt er die Datei wieder):
    .venv\\Scripts\\python lernen_neu_aufbauen.py

Gebuendelt wird wie im Server: aufeinanderfolgende ungestoerte Schichten gleicher Tempostufe, bis mindestens 20 s
zusammen sind. Gestoerte Schichten (mit Grund in layers.jsonl) bleiben draussen.
"""
import glob, gzip, json, os, shutil, sys, time

import details
import gcodeview

BASE = os.path.dirname(os.path.abspath(__file__))
LEARN_FILE = os.path.join(BASE, "data", "learning.json")
BUNDLE_MIN = 20.0
MAX_OBS = 800


def main():
    contexts, started = {}, time.time()
    # Ein nachgetragener Druck hat keine Druckerkennung im Archiv: dann gilt die des einzigen bekannten Druckers
    known_printers = set()
    for folder in glob.glob(os.path.join(BASE, "archive", "2*")):
        try:
            known_printers.add(json.load(open(os.path.join(folder, "meta.json"), encoding="utf-8")).get("printer"))
        except (OSError, ValueError):
            pass
    known_printers.discard(None)
    fallback = known_printers.pop() if len(known_printers) == 1 else "?"
    for folder in sorted(glob.glob(os.path.join(BASE, "archive", "2*"))):
        try:
            meta = json.load(open(os.path.join(folder, "meta.json"), encoding="utf-8"))
            model = gcodeview.parse_archived(gzip.open(os.path.join(folder, "plate.gcode.gz"), "rt", encoding="utf-8").read(), folder)
            records = [json.loads(line) for line in open(os.path.join(folder, "layers.jsonl"), encoding="utf-8") if line.strip()]
        except (OSError, ValueError) as error:
            print("uebersprungen:", os.path.basename(folder), error); continue
        conditions, serial, layers = model["conditions"], meta.get("printer") or fallback, model["layers"]
        bundle, bundles_made = None, 0

        def close_bundle():
            nonlocal bundle, bundles_made
            if bundle and bundle["y"] >= BUNDLE_MIN:
                key = f'{serial}|{conditions.get("material", "?")}|{conditions.get("nozzle", "?")}|{conditions.get("profile", "?")}|T{bundle["lvl"]}'
                label = f'{conditions.get("material", "?")}, Düse {conditions.get("nozzle", "?")} mm, {conditions.get("profile", "?")}, Tempo {details.SPEED.get(bundle["lvl"], bundle["lvl"])}'
                context = contexts.setdefault(key, {"label": label, "obs": []})
                context["obs"].append({"t": bundle["t"], "job": meta.get("job", ""), "n": bundle["n"], "n2": bundle["n2"], "y": round(bundle["y"], 2),
                                   "a": [round(value, 3) for value in bundle["a"]], "b": [round(value, 3) for value in bundle["b"]]})
                bundles_made += 1
            bundle = None

        for record in records:
            layer_number, speed_level = record.get("n", 0), record.get("lvl") or 2
            if record.get("why") or record.get("n2") or not record.get("actual") or not 1 <= layer_number <= len(layers):
                close_bundle(); continue
            if bundle and (bundle["n2"] != layer_number - 1 or bundle["lvl"] != speed_level):
                close_bundle()
            if not bundle:
                bundle = {"n": layer_number, "n2": layer_number, "lvl": speed_level, "y": 0.0, "t": record.get("t", 0),
                       "a": [0.0] * len(gcodeview.DEFAULTS["a"]), "b": [0.0] * len(gcodeview.DEFAULTS["b"])}
            bundle["n2"] = layer_number; bundle["t"] = record.get("t", bundle["t"])
            bundle["y"] += record["actual"] * (record.get("speed") or 1.0)           # auf 100 % Tempo umgerechnet
            for mode in ("a", "b"):
                bundle[mode] = [total + part for total, part in zip(bundle[mode], gcodeview.features(layers[layer_number - 1], mode))]
            if layer_number == 1:
                # erste Schicht: nicht zu den übrigen Messungen, sondern in die getrennte Liste (Server: first_layer_factor_for)
                key = f'{serial}|{conditions.get("material", "?")}|{conditions.get("nozzle", "?")}|{conditions.get("profile", "?")}|T{speed_level}'
                label = f'{conditions.get("material", "?")}, Düse {conditions.get("nozzle", "?")} mm, {conditions.get("profile", "?")}, Tempo {details.SPEED.get(speed_level, speed_level)}'
                contexts.setdefault(key, {"label": label, "obs": []}).setdefault("first", []).append(
                    {"t": bundle["t"], "job": meta.get("job", ""), "y": round(bundle["y"], 2), "b": [round(value, 3) for value in bundle["b"]]})
                bundle = None
                continue
            if bundle["y"] >= BUNDLE_MIN:
                close_bundle()
        close_bundle()
        print(f'{os.path.basename(folder)[:60]:<60} {len(records):>4} Schichten -> {bundles_made:>4} Messungen')
    for context in contexts.values():
        context["obs"] = context["obs"][-MAX_OBS:]
    backup = LEARN_FILE + time.strftime(".%Y%m%d-%H%M%S.alt")
    changes = None           # gemessene Unterbrechungen je Filamentwechsel: stehen nicht im Archiv, also aus der alten Datei übernehmen
    if os.path.exists(LEARN_FILE):
        shutil.copy2(LEARN_FILE, backup)
        try:
            with open(LEARN_FILE, encoding="utf-8") as old_learn_file:
                changes = json.load(old_learn_file).get("changes")
        except (OSError, ValueError):
            pass
    with open(LEARN_FILE + ".tmp", "w", encoding="utf-8") as learn_file:
        json.dump({"version": 1, "types": gcodeview.TYPES, "contexts": contexts, "changes": changes}, learn_file)
    os.replace(LEARN_FILE + ".tmp", LEARN_FILE)
    print(f"\nGeschrieben: {LEARN_FILE} ({time.time() - started:.0f} s). Alte Datei gesichert als {os.path.basename(backup)}")
    for key, context in contexts.items():
        weights = gcodeview.fit([(measurement["y"], measurement["b"]) for measurement in context["obs"]], "b")
        print(f'  {context["label"]}: {len(context["obs"])} Messungen | Eckentempo {gcodeview.CF_LO + weights[gcodeview.NT] * (gcodeview.CF_HI - gcodeview.CF_LO):.2f}-fach, '
              f'Beschleunigung etwa {100 * (gcodeview.ACC_LO + weights[gcodeview.NT + 2] * (1 - gcodeview.ACC_LO)):.0f} % des Werts im G-Code')


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
