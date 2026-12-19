"""Formel der Zeitberechnung mit den schon gelernten Messungen durchrechnen ("Was wäre die beste Mischung gewesen?").

Im Lerngedächtnis steht zu jeder Messung, wie lange ein Bündel von Schichten wirklich gedauert hat und welche Anteile
(Linienarten, Ecken, Bahnanfänge, Beschleunigung) es laut G-Code hatte. Damit lässt sich jede Variante der Anpassung
nachträglich ausprobieren, ohne etwas zu drucken und ohne den G-Code neu zu lesen.

Ehrlich bewertet wird so: Die Messungen jeder Druckbedingung werden in zeitlich zusammenhängende Abschnitte geteilt
(jeder Druck für sich, lange Drucke in bis zu sechs Stücke von mindestens zehn Minuten). Jeder Abschnitt wird mit
Faktoren vorhergesagt, die nur aus den ÜBRIGEN Abschnitten gelernt wurden - die Variante sieht also nie, was sie
vorhersagen soll. Sonst gewänne immer die Variante mit den meisten Stellschrauben.

Maßstab ist wie auf der Seite die Abweichung über Fenster von etwa drei Minuten Druckzeit, mit dem "Niveau je Druck"
(dem einen Faktor, der dem laufenden Druck folgt), so wie der Server im Betrieb rechnet.

Grenzen: Gibt es zu einer Bedingung nur einen Druck, stammen Lern- und Prüfabschnitte aus demselben Druck; das ist
milder als ein wirklich fremder Druck. Und bei wenigen Drucken können kleine Unterschiede zwischen Varianten Zufall
sein - deshalb wird nur empfohlen, was merklich besser ist.
"""
import math

import gcodeview

WIN_S, WIN_MIN = 180.0, 90.0            # wie auf der Seite (web/index.html, Schätzung prüfen)
LEVEL_MEMORY, LEVEL_PRIOR = 120.0, 30.0  # wie im Server (level_of)
CHUNK_S, CHUNK_MAX = 600.0, 6
MIN_GAIN = 0.10                          # Prozentpunkte: darunter gilt eine Variante nicht als besser

GROUP_TEXT = {"einzeln": "ein Faktor je Linienart", "gruppen": "vier Gruppen (Wände, Flächen, Stützen/Sonstiges, Leerfahrten)",
              "eins": "ein gemeinsamer Faktor"}


def variants():
    result = []
    for grouping in ("einzeln", "gruppen", "eins"):
        for keep in (1.0, 3.0, 10.0, 30.0):
            for ecken in (True, False):
                for beschl in (True, False):
                    result.append({"keep": keep, "gruppen": grouping, "ecken": ecken, "beschl": beschl})
    return result


def label(opts):
    learned = [name for name, enabled in (("Eckentempo", opts["ecken"]), ("Beschleunigung", opts["beschl"])) if enabled]
    brake = {1.0: "schwache", 3.0: "mittlere", 10.0: "starke", 30.0: "sehr starke"}.get(opts["keep"], f'{opts["keep"]:g}')
    return f'{GROUP_TEXT[opts["gruppen"]]}, {brake} Bremse, ' + ("lernt " + " und ".join(learned) if learned else "Ecken und Beschleunigung fest")


def _prints(obs):
    """Messungen einer Bedingung in einzelne Drucke teilen (neuer Druck: andere Kennung oder Schichtnummer fällt zurück)."""
    prints, current, last_job, last_layer = [], [], None, -1
    for measurement in obs:
        layer_number = measurement.get("n", 0)
        if current and (measurement.get("job") != last_job or layer_number <= last_layer):
            prints.append(current); current = []
        current.append(measurement); last_job, last_layer = measurement.get("job"), measurement.get("n2", layer_number)
    if current:
        prints.append(current)
    return prints


def _folds(obs):
    """Zusammenhängende Abschnitte: jeder Druck für sich, lange Drucke in Stücke."""
    folds = []
    for print_obs in _prints(obs):
        total = sum(measurement["y"] for measurement in print_obs)
        pieces_left = min(CHUNK_MAX, max(1, int(total // CHUNK_S)))
        piece_seconds, current, seconds = total / pieces_left, [], 0.0
        for measurement in print_obs:
            current.append(measurement); seconds += measurement["y"]
            if seconds >= piece_seconds and len(folds) + 1 and len(current) and pieces_left > 1:
                folds.append(current); current, seconds, pieces_left = [], 0.0, pieces_left - 1
        if current:
            folds.append(current)
    return [fold for fold in folds if fold]


def _windows(test, weights):
    """Abweichung in Prozent je Zeitfenster, (mit Niveau, ohne Niveau)."""
    deviations = []
    level_measured = level_calculated = 0.0                      # Niveau: verblassende Summen echt / gerechnet
    window_measured = window_with_level = window_plain = 0.0                 # Fenster: echt, gerechnet mit Niveau, gerechnet ohne
    for measurement in test:
        measured, predicted = measurement["y"], gcodeview.predict(measurement["b"], weights)
        level = min(1.25, max(0.8, (level_measured + LEVEL_PRIOR) / (level_calculated + LEVEL_PRIOR)))
        window_measured += measured; window_with_level += predicted * level; window_plain += predicted
        fade = math.exp(-measured / LEVEL_MEMORY)
        level_measured, level_calculated = level_measured * fade + measured, level_calculated * fade + predicted
        if window_measured >= WIN_S:
            deviations.append(((window_with_level - window_measured) / window_measured * 100,
                        (window_plain - window_measured) / window_measured * 100))
            window_measured = window_with_level = window_plain = 0.0
    if window_measured >= WIN_MIN:
        deviations.append(((window_with_level - window_measured) / window_measured * 100,
                    (window_plain - window_measured) / window_measured * 100))
    return deviations


def _score(errs):
    if not errs:
        return None
    magnitudes = sorted(abs(error) for error in errs)
    return {"mean": round(sum(magnitudes) / len(magnitudes), 3), "p90": round(magnitudes[min(len(magnitudes) - 1, int(len(magnitudes) * 0.9))], 2), "n": len(magnitudes)}


def run(contexts, current=None, progress=None):
    """contexts: learn["contexts"] (wird nur gelesen). current: zurzeit benutzte Einstellung (None = Werk).
    Rückgabe: {"rows": [...], "best": i, "current": i, "advice": text, "data": {...}}"""
    current = dict(gcodeview.FIT_DEFAULT, **(current or {}))
    sets = []                                    # je Bedingung: (Abschnitte, Name)
    skipped = []
    for key, context in contexts.items():
        obs = [measurement for measurement in context.get("obs", []) if measurement.get("y", 0) >= 3 and measurement.get("b")]
        folds = _folds(obs)
        if len(folds) >= 2:
            sets.append((folds, context.get("label", key)))
        elif obs:
            skipped.append(context.get("label", key))
    print_count = sum(len(_prints([measurement for fold in folds for measurement in fold])) for folds, _ in sets)
    data = {"contexts": len(sets), "prints": print_count, "folds": sum(len(context_folds) for context_folds, _ in sets),
            "obs": sum(len(fold) for context_folds, _ in sets for fold in context_folds),
            "hours": round(sum(measurement["y"] for context_folds, _ in sets for fold in context_folds for measurement in fold) / 3600, 1), "skipped": skipped}
    if not sets:
        return {"rows": [], "data": data, "advice": "Zu wenig gelernte Messungen: Es braucht mindestens zwanzig Minuten "
                                                    "Druckzeit unter derselben Bedingung."}
    all_variants = variants()
    rows = []
    # Vergleichswert: gar nicht lernen (Werkswerte der Formel)
    baseline_errors = [pair for folds, _ in sets for fold in folds for pair in _windows(fold, gcodeview.DEFAULTS["b"])]
    base = {"id": -1, "label": "ohne Lernen (nur die Rechnung)", "opts": None,
            "with": _score([with_level for with_level, _ in baseline_errors]), "raw": _score([without_level for _, without_level in baseline_errors])}
    for variant_index, opts in enumerate(all_variants):
        errs = []
        for folds, _ in sets:
            for i, test in enumerate(folds):
                train = [(observation["y"], observation["b"]) for j, fold in enumerate(folds) if j != i for observation in fold]
                errs += _windows(test, gcodeview.fit(train, "b", opts=opts))
        rows.append({"id": variant_index, "label": label(opts), "opts": opts,
                     "with": _score([with_level for with_level, _ in errs]), "raw": _score([without_level for _, without_level in errs])})
        if progress:
            progress(variant_index + 1, len(all_variants))
    same = lambda first, second: all(first[option] == second[option] for option in ("keep", "gruppen", "ecken", "beschl"))
    current_id = next((row["id"] for row in rows if same(row["opts"], current)), None)
    order = sorted(rows, key=lambda row: (row["with"]["mean"], row["with"]["p90"]))
    best = order[0]
    current_row = next((row for row in rows if row["id"] == current_id), None)
    percent_text = lambda value: f"{value:.2f}".replace(".", ",") + " %"
    if current_row is None:
        advice = "Die zurzeit benutzte Einstellung gehört nicht zu den durchgerechneten Varianten."
    elif best["id"] == current_id or current_row["with"]["mean"] - best["with"]["mean"] < MIN_GAIN:
        advice = (f'Die jetzige Einstellung ist praktisch so gut wie die beste Variante ({percent_text(current_row["with"]["mean"])} gegenüber '
                  f'{percent_text(best["with"]["mean"])}). Der Unterschied ist kleiner als die Unsicherheit dieser Rechnung, eine Änderung lohnt nicht.')
        best = current_row
    else:
        advice = (f'Die beste Variante liegt bei {percent_text(best["with"]["mean"])} mittlerer Abweichung, die jetzige bei '
                  f'{percent_text(current_row["with"]["mean"])}.')
    return {"rows": [base] + order, "best": best["id"], "current": current_id, "advice": advice, "data": data}
