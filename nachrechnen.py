"""Nachrechnen: alle archivierten Drucke noch einmal durchrechnen.

Liest jeden Ordner in archive/ (G-Code + gemessene Schichtdauern), zerlegt den G-Code mit dem AKTUELLEN Rechenweg
(gcodeview.py) und beantwortet je Druckbedingung und Rechenverfahren:

  1. Wie gut waeren die Werkswerte gewesen?
  2. Welche Werte haetten am besten gepasst, und wie genau waere es damit gewesen (Bestfall)?
  3. Ehrliche Pruefung: Werte aus einem Teil der Daten bestimmen, am anderen Teil testen.
  4. Wie gut war es im Verlauf, wenn von Schicht zu Schicht gelernt wird (so wie der Server es live macht)?
  5. Welche Schichten passen auch mit den besten Werten nicht - und was ist an ihnen besonders?

Aendert nichts am Lerngedaechtnis des Servers. Der Bericht steht zusaetzlich in archive/nachrechnen_bericht.txt.

Aufruf:  .venv\\Scripts\\python nachrechnen.py        (oder Doppelklick auf nachrechnen.bat)
"""
import gzip, json, os, statistics, sys, time

import gcodeview

BASE = os.path.dirname(os.path.abspath(__file__))
ARCHIVE = os.path.join(BASE, "archive")
MODES = (("b", "Bewegungssimulation"), ("a", "Zuschläge (Weg/Vorschub)"))
SPEED = {1: "Leise", 2: "Standard", 3: "Sport", 4: "Ludicrous"}
out_lines = []


def out(text=""):
    out_lines.append(text)
    print(text)


def load():
    prints = []
    if not os.path.isdir(ARCHIVE):
        return prints
    for name in sorted(os.listdir(ARCHIVE)):
        folder = os.path.join(ARCHIVE, name)
        gcode_path, layers_path = os.path.join(folder, "plate.gcode.gz"), os.path.join(folder, "layers.jsonl")
        if not (os.path.isfile(gcode_path) and os.path.isfile(layers_path)):
            continue
        try:
            meta = json.load(open(os.path.join(folder, "meta.json"), encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        with gzip.open(gcode_path, "rt", encoding="utf-8") as gcode_file:
            model = gcodeview.parse_archived(gcode_file.read(), os.path.dirname(gcode_path))
        layers = []
        for line in open(layers_path, encoding="utf-8"):
            try:
                layers.append(json.loads(line))
            except ValueError:
                pass
        prints.append({"name": meta.get("job") or name, "dir": name, "cond": model["conditions"], "L": model["layers"], "tl": layers})
    return prints


BUNDLE_MIN = 20.0   # wie im Server: kurze Schichten werden zusammengefasst, bis mindestens 20 s gemessen sind


def bundle(rows):
    """Direkt aufeinanderfolgende Schichten desselben Drucks zusammenfassen, bis BUNDLE_MIN erreicht ist.
    Die Summe der Einzelzeiten ist genau die Zeit vom ersten bis zum letzten Schichtwechsel, also nur einmal
    mit der Sekunden-Unschaerfe des Druckers behaftet. Reste unter 10 s werden weggelassen."""
    out_rows, current = [], None
    def close_bundle():
        nonlocal current
        if current and current["actual"] >= 10:
            out_rows.append(current)
        current = None
    for row in rows:
        if current and (current["print"] != row["print"] or current["n2"] != row["n"] - 1):
            close_bundle()
        if not current:
            current = {"print": row["print"], "n": row["n"], "n2": row["n"], "actual": 0.0, "speed": 1.0, "k": 0,
                   "L": {"Ta": [0.0] * gcodeview.NT, "Tb": [0.0] * gcodeview.NK, "As": 0, "Bd": 0.0, "P": 0, "Ba": 0.0, "K": 0}}
        current["n2"] = row["n"]; current["k"] += 1
        current["actual"] += row["actual"] * row["speed"]            # auf 100 % Tempo umgerechnet
        for key in ("Ta", "Tb"):
            current["L"][key] = [total + part for total, part in zip(current["L"][key], row["L"][key])]
        for key in ("As", "Bd", "P", "Ba", "K"):
            current["L"][key] += row["L"].get(key, 0)
        if current["actual"] >= BUNDLE_MIN:
            close_bundle()
    close_bundle()
    return out_rows


def stats(errs, actuals):
    """errs: Vorhersage - echt (Sekunden)."""
    relative = [abs(error) / actual * 100 for error, actual in zip(errs, actuals)]
    return {"mean": statistics.mean(relative), "median": statistics.median(relative), "max": max(relative),
            "time": sum(abs(error) for error in errs) / sum(actuals) * 100, "bias": sum(errs) / sum(actuals) * 100}


def fmt(stat):
    return (f'mittel {stat["mean"]:5.1f} %   Median {stat["median"]:5.1f} %   größte {stat["max"]:5.0f} %   '
            f'zeitgewichtet {stat["time"]:4.1f} %   Schieflage {stat["bias"]:+5.1f} %')


def evaluate(rows, weights):
    return [gcodeview.predict(row["u"], weights) / row["speed"] - row["actual"] for row in rows]


def weights_text(mode, weights, support):
    lines = []
    tail = len(weights) - 4                    # dahinter: Ecken, Bahnanfang, Beschleunigung, kurze Deckflaechen-Bahn
    for i, name in enumerate(gcodeview.TYPES if mode == "a" else gcodeview.TIME_NAMES):
        if support[i] < 1:
            continue
        percent = (weights[i] - 1) * 100
        text = "läuft wie berechnet" if abs(percent) < 1.5 else f'{abs(percent):.1f} % {"langsamer" if percent > 0 else "schneller"} als berechnet'
        lines.append(f"      {name:<26} {text:<34} (Grundlage: {support[i]:.0f} s gemessene Zeit)")
    if mode == "a":
        lines.append(f"      Zuschlag je Ecke  {weights[tail] * 1000:.2f} ms")
    else:
        lines.append(f"      Eckentempo        etwa {gcodeview.CF_LO + weights[tail] * (gcodeview.CF_HI - gcodeview.CF_LO):.1f} mm/s durch eine 90-Grad-Ecke")
    lines.append(f"      Zeit je Bahnanfang {weights[tail + 1] * 1000:.0f} ms")
    if mode != "a":
        lines.append(f"      Beschleunigung    etwa {100 * (gcodeview.ACC_LO + weights[tail + 2] * (gcodeview.ACC_HI - gcodeview.ACC_LO)):.0f} % des Werts im G-Code")
    return "\n".join(lines)


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    started = time.time()
    prints = load()
    out("Nachrechnen der archivierten Drucke  –  " + time.strftime("%d.%m.%Y %H:%M"))
    out("=" * 100)
    if not prints:
        out("Im Ordner archive/ liegt noch kein Druck mit gemessenen Schichten.")
        return
    # Schichten nach Bedingungen ordnen
    contexts, skipped = {}, {}
    for print_index, archived in enumerate(prints):
        for measured in archived["tl"]:
            layer_number = measured.get("n")
            if not isinstance(layer_number, int) or not 1 <= layer_number <= len(archived["L"]):
                continue
            why = measured.get("why") or ("mehrere Schichten zusammen gemessen" if measured.get("n2") else "") or ("zu kurz" if measured.get("actual", 0) < 3 else "")
            if why:
                skipped[why.split(" (")[0].split(",")[0]] = skipped.get(why.split(" (")[0].split(",")[0], 0) + 1
                continue
            conditions = archived["cond"]
            key = f'{conditions["material"]}, Düse {conditions["nozzle"]} mm, {conditions["profile"]}, Tempo {SPEED.get(measured.get("lvl"), measured.get("lvl"))}'
            contexts.setdefault(key, []).append({"print": print_index, "n": layer_number, "actual": measured["actual"], "speed": measured.get("speed") or 1.0, "L": archived["L"][layer_number - 1]})
    out(f"{len(prints)} Drucke im Archiv:")
    for archived in prints:
        undisturbed = sum(1 for measured in archived["tl"] if not measured.get("why") and not measured.get("n2") and measured.get("actual", 0) >= 3)
        out(f'  - {archived["name"]}: {len(archived["L"])} Schichten im G-Code, {len(archived["tl"])} gemessen, davon {undisturbed} ungestört')
    if skipped:
        out("Nicht verwendet: " + ", ".join(f"{count}× {reason}" for reason, count in sorted(skipped.items(), key=lambda item: -item[1])))

    for key, single in contexts.items():
        bundled = bundle(single)
        out(); out("#" * 100); out(f"BEDINGUNGEN: {key}")
        out(f"{len(single)} ungestörte Schichten aus {len({row['print'] for row in single})} Druck(en), "
            f"zusammengefasst zu {len(bundled)} Messungen von mindestens {BUNDLE_MIN:.0f} s")
        if len(bundled) < 3:
            out("  Zu wenige Messungen für eine Auswertung."); continue
        for mode, mode_name in MODES:
            rows = [dict(row, u=gcodeview.features(row["L"], mode)) for row in bundled]
            actuals = [row["actual"] for row in rows]
            fit_rows = lambda subset: [(row["actual"] * row["speed"], row["u"]) for row in subset]
            out(); out(f"--- Verfahren: {mode_name} " + "-" * (80 - len(mode_name)))
            # 1 Werkswerte
            out("  1. Werkswerte (ohne Lernen):       " + fmt(stats(evaluate(rows, gcodeview.DEFAULTS[mode]), actuals)))
            # 2 Bestfall
            best_weights = gcodeview.fit(fit_rows(rows), mode)
            best_errors = evaluate(rows, best_weights)
            out("  2. Beste Werte im Nachhinein:      " + fmt(stats(best_errors, actuals)))
            # 3 ehrliche Pruefung
            print_ids = sorted({row["print"] for row in rows})
            if len(print_ids) >= 2:
                errs, acts = [], []
                for print_id in print_ids:
                    train, test = [row for row in rows if row["print"] != print_id], [row for row in rows if row["print"] == print_id]
                    weights = gcodeview.fit(fit_rows(train), mode)
                    errs += evaluate(test, weights); acts += [row["actual"] for row in test]
                out("  3. Ehrliche Prüfung (je ein Druck  " + fmt(stats(errs, acts)))
                out("     weggelassen, an ihm getestet):")
            elif len(rows) >= 8:
                errs, acts = [], []
                for part in (0, 1):
                    train, test = [row for i, row in enumerate(rows) if i % 2 != part], [row for i, row in enumerate(rows) if i % 2 == part]
                    weights = gcodeview.fit(fit_rows(train), mode)
                    errs += evaluate(test, weights); acts += [row["actual"] for row in test]
                out("  3. Ehrliche Prüfung (nur ein Druck:" + fmt(stats(errs, acts))[1:])
                out("     jede zweite Schicht gelernt, an den anderen getestet)")
            else:
                out("  3. Ehrliche Prüfung: zu wenige Schichten")
            # 4 Verlauf wie live
            errs, seen = [], []
            for row in rows:
                weights = gcodeview.fit(fit_rows(seen), mode)
                errs.append(gcodeview.predict(row["u"], weights) / row["speed"] - row["actual"]); seen.append(row)
            out("  4. Im Verlauf gelernt (wie live):  " + fmt(stats(errs, actuals)))
            if len(rows) >= 20:
                half = len(rows) // 2
                out("       erste Hälfte:                 " + fmt(stats(errs[:half], actuals[:half])))
                out("       zweite Hälfte:                " + fmt(stats(errs[half:], actuals[half:])))
            # Werte
            support = [sum(row["u"][i] for row in rows) for i in range(len(rows[0]["u"]) - 4)]
            out("  Beste Werte (aus allen Schichten dieser Bedingungen):")
            out(weights_text(mode, best_weights, support))
            # 5 schlechteste Schichten
            worst = sorted(zip(rows, best_errors), key=lambda pair: -abs(pair[1]) / pair[0]["actual"])[:8]
            out("  5. Messungen, die auch mit den besten Werten am schlechtesten passen:")
            out("       Druck                          Schichten    echt   gerechnet  Abw.    Bahnen  Segm.  größte Anteile")
            for row, error in worst:
                type_times = row["L"]["Ta" if mode == "a" else "Tb"]; total = sum(type_times) or 1
                type_names = gcodeview.TYPES if mode == "a" else gcodeview.TIME_NAMES
                top = sorted(range(len(type_times)), key=lambda i: -type_times[i])[:2]
                share = ", ".join(f"{type_names[i]} {type_times[i] / total * 100:.0f} %" for i in top if type_times[i] > 0)
                span = str(row["n"]) if row["n2"] == row["n"] else f'{row["n"]}-{row["n2"]}'
                out(f'       {prints[row["print"]]["name"][:30]:<30} {span:>9}  {row["actual"]:6.1f}s  {row["actual"] + error:7.1f}s  {error / row["actual"] * 100:+5.0f} %  '
                    f'{row["L"]["P"]:>6}  {row["L"]["As"]:>5}  {share}')
    out(); out(f"Fertig in {time.time() - started:.1f} s.")
    out("Lesehilfe: „mittel“ = mittlere Abweichung je Schicht; „zeitgewichtet“ = Summe aller Abweichungen geteilt durch die")
    out("gesamte Druckzeit (lange Schichten zählen mehr); „Schieflage“ = im Schnitt zu lang (+) oder zu kurz (−) geschätzt.")
    out("Zeile 2 ist der Bestfall und zu optimistisch, weil an denselben Schichten gelernt und geprüft wird. Zeile 3 ist ehrlicher.")
    with open(os.path.join(ARCHIVE, "nachrechnen_bericht.txt"), "w", encoding="utf-8") as report_file:
        report_file.write("\n".join(out_lines) + "\n")


if __name__ == "__main__":
    main()
