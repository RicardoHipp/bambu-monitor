"""Lerngedaechtnis (data/learning.json) aus dem Druck-Archiv neu aufbauen.

Noetig, wenn sich die Zeitformel aendert (z. B. ein neuer Anteil dazukommt): Die gespeicherten Messungen enthalten
die Anteile jedes Abschnitts nach der alten Formel und passen dann nicht mehr. Das Archiv enthaelt dagegen den G-Code
und die gemessenen Abschnitte (segments.jsonl: von welchem Messpunkt zu welchem, wie lange), daraus laesst sich alles
neu berechnen.

Gemessen wird seit dem 20.12.2026 in Abschnitten von Messpunkt zu Messpunkt (Fortschrittsmarke oder Schichtwechsel,
siehe server.measure_segment). Aeltere Drucke im Archiv haben nur Schichtzeiten (layers.jsonl) und werden uebergangen.

Aufruf (Server vorher beenden, sonst ueberschreibt er die Datei wieder):
    .venv\\Scripts\\python lernen_neu_aufbauen.py

Gestoerte Abschnitte (mit Grund in segments.jsonl) bleiben draussen.
"""
import glob, gzip, json, os, shutil, sys, time

import details
import gcodeview

BASE = os.path.dirname(os.path.abspath(__file__))
LEARN_FILE = os.path.join(BASE, "data", "learning.json")
LEARN_VERSION = 5            # wie server.LEARN_VERSION
MAX_OBS = 6000               # wie server.MAX_OBS
FIRST_LAYER_KEEP_SEGMENTS = 300


def shares_at(layers, layer_number, point_id):
    """Anteile der Rechnung vom Beginn der Schicht bis zum Messpunkt point_id (["L", n] Schichtbeginn, ["E", n2] Ende der
    Schicht n2, ["P", Prozent] oder ["R", Restminuten] die Marke, an der dieser Wert zum ersten Mal steht). None, wenn es
    den Punkt in dieser Druckdatei nicht gibt."""
    kind, value = point_id
    if kind == "L":
        return [0.0] * len(gcodeview.DEFAULTS["b"])
    if kind == "E":
        finished = layers[layer_number - 1:value]
        return [sum(column) for column in zip(*(gcodeview.features(layer, "b") for layer in finished))] if finished else None
    last_percent = last_remaining = None
    if layer_number >= 2 and layers[layer_number - 2].get("marks"):
        last_percent, last_remaining = layers[layer_number - 2]["marks"][-1][:2]
    for entry in layers[layer_number - 1].get("marks") or []:
        percent, remaining, shares = entry[:3]
        if (kind == "P" and percent == value and percent != last_percent) or (kind == "R" and remaining == value and remaining != last_remaining):
            return shares
        last_percent, last_remaining = percent, remaining
    return None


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
        if not os.path.isfile(os.path.join(folder, "segments.jsonl")):
            continue                                  # Druck aus der Zeit vor den Abschnitten
        try:
            meta = json.load(open(os.path.join(folder, "meta.json"), encoding="utf-8"))
            model = gcodeview.parse_archived(gzip.open(os.path.join(folder, "plate.gcode.gz"), "rt", encoding="utf-8").read(), folder, with_marks=True)
            records = [json.loads(line) for line in open(os.path.join(folder, "segments.jsonl"), encoding="utf-8") if line.strip()]
        except (OSError, ValueError) as error:
            print("uebersprungen:", os.path.basename(folder), error); continue
        conditions, serial, layers = model["conditions"], meta.get("printer") or fallback, model["layers"]
        used = 0
        for record in records:
            layer_number, speed_level = record.get("n", 0), record.get("lvl") or 2
            if record.get("why") or not record.get("actual") or not 1 <= layer_number <= len(layers) or not record.get("from") or not record.get("to"):
                continue
            begin, finish = shares_at(layers, layer_number, record["from"]), shares_at(layers, layer_number, record["to"])
            if begin is None or finish is None:
                continue
            features = [round(max(0.0, end - start) if index < gcodeview.NK else end - start, 3) for index, (start, end) in enumerate(zip(begin, finish))]
            key = f'{serial}|{conditions.get("material", "?")}|{conditions.get("nozzle", "?")}|{conditions.get("profile", "?")}|T{speed_level}'
            label = f'{conditions.get("material", "?")}, Düse {conditions.get("nozzle", "?")} mm, {conditions.get("profile", "?")}, Tempo {details.SPEED.get(speed_level, speed_level)}'
            context = contexts.setdefault(key, {"label": label, "obs": []})
            row = {"t": record.get("t", 0), "job": meta.get("key") or meta.get("job", ""), "y": round(record["actual"] * (record.get("speed") or 1.0), 2), "b": features}
            if layer_number == 1:
                context.setdefault("first", []).append(row)       # erste Schicht: getrennte Liste (Server: first_layer_factor_for)
            else:
                context["obs"].append(dict(row, n=layer_number))
            used += 1
        print(f'{os.path.basename(folder)[:60]:<60} {len(records):>4} Abschnitte -> {used:>4} Messungen')
    for context in contexts.values():
        context["obs"] = context["obs"][-MAX_OBS:]
        if context.get("first"): context["first"] = context["first"][-FIRST_LAYER_KEEP_SEGMENTS:]
    backup = LEARN_FILE + time.strftime(".%Y%m%d-%H%M%S.alt")
    changes = None           # gemessene Unterbrechungen je Filamentwechsel: stehen nicht im Archiv, also aus der alten Datei übernehmen
    lead = None              # gelernter Vorlauf der Meldungen je Drucker: ebenfalls aus der alten Datei übernehmen
    if os.path.exists(LEARN_FILE):
        shutil.copy2(LEARN_FILE, backup)
        try:
            with open(LEARN_FILE, encoding="utf-8") as old_learn_file:
                old_learn = json.load(old_learn_file)
                changes = old_learn.get("changes"); lead = old_learn.get("lead")      # der gelernte Vorlauf je Drucker bleibt erhalten
        except (OSError, ValueError):
            pass
    with open(LEARN_FILE + ".tmp", "w", encoding="utf-8") as learn_file:
        json.dump({"version": LEARN_VERSION, "types": gcodeview.TIME_NAMES, "contexts": contexts, "changes": changes, "lead": lead}, learn_file)
    os.replace(LEARN_FILE + ".tmp", LEARN_FILE)
    print(f"\nGeschrieben: {LEARN_FILE} ({time.time() - started:.0f} s). Alte Datei gesichert als {os.path.basename(backup)}")
    for key, context in contexts.items():
        weights = gcodeview.fit([(measurement["y"], measurement["b"]) for measurement in context["obs"]], "b")
        print(f'  {context["label"]}: {len(context["obs"])} Messungen | Eckentempo etwa {gcodeview.CF_LO + weights[gcodeview.NK] * (gcodeview.CF_HI - gcodeview.CF_LO):.1f} mm/s, '
              f'Beschleunigung etwa {100 * (gcodeview.ACC_LO + weights[gcodeview.NK + 2] * (gcodeview.ACC_HI - gcodeview.ACC_LO)):.0f} % des Werts im G-Code')


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
