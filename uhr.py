"""Uhr der Animation: Wo steht der Druck gerade?

Der Drucker meldet nur gelegentlich, wo er ist - bei einem Schichtwechsel und an den Fortschrittsmarken des Slicers,
je nach Druck alle 10 bis 60 Sekunden. Dazwischen laeuft diese Uhr nach der gerechneten Druckzeit weiter und naehert
sich bei jeder Meldung dem gemeldeten Stand sanft an. Die Seite zeichnet nur, was die Uhr sagt.

Bis 21.12.2026 lief die Uhr im Browser. Dort hatte jedes offene Fenster seine eigene, sie begann bei jedem Neuladen von
vorn, wurde im Hintergrund vom Browser gedrosselt (und schoss dann um mehrere Sekunden ueber), und nachvollziehen liess
sich ihr Verhalten nur beim Zusehen. Hier laeuft sie durch, ist fuer alle gleich, und aufgezeichnete Drucke lassen sich
durch genau diesen Code spielen.

Die Uhr zaehlt die gerechnete Druckzeit ueber den ganzen Druck (print_time, Sekunden bei 100 % Tempo). Daraus ergeben
sich Schicht und Stelle in der Schicht.

Regeln, alle an Aufzeichnungen nachgerechnet (siehe CHANGELOG):
  - Eine Meldung ist kein genauer Zeitpunkt: Ihr Zeitpunkt streut um etwa 0,5 s. An einem Messpunkt bleibt deshalb die
    Haelfte der Abweichung stehen, hoechstens HELD_MAX_SECONDS; was stehen bleibt, zeigt sich am naechsten Messpunkt
    wieder oder hebt sich dort auf. Zeigt die Abweichung zweimal hintereinander deutlich in dieselbe Richtung, bleibt
    nichts stehen: Dann liegt die Rechnung daneben, nicht die Meldung.
  - Was auszugleichen ist, wird auf SETTLE_SHARE des ueblichen Abstands zwischen zwei Messpunkten verteilt, mindestens
    SETTLE_MIN_SECONDS und hoechstens SETTLE_MAX_SECONDS. Die Uhr laeuft dabei hoechstens MAX_RATE_CHANGE schneller oder
    langsamer und aendert ihr Tempo hoechstens um RATE_SLEW_PER_SECOND je Sekunde: Sie faehrt ins Aufholen hinein und
    wieder heraus, die Duese steht nie und springt nie zurueck.
  - Bis etwa STOP_LEAD_SECONDS darf die Uhr in die Schicht nach der gemeldeten hineinlaufen, dann haelt sie an und wartet
    auf den Drucker.
  - Nur bei grosser Abweichung (ueber HARD_RESET_SECONDS) oder nach einer Pause wird sie neu gestellt.
"""
import math

REPORT_LAG_SECONDS = 0.52          # so lange liegt der echte Moment im Mittel vor der Meldung (der Drucker meldet etwa jede Sekunde)
TIME_CONSTANT_SECONDS = 4.0        # Aufholzeit, solange noch kein Messpunkt eine eigene festgelegt hat
MAX_RATE_CHANGE = 0.15
STOP_LEAD_SECONDS = 4.0
HARD_RESET_SECONDS = 9.0
HELD_SHARE, HELD_MAX_SECONDS, SAME_DIRECTION_SECONDS = 0.5, 1.0, 0.8
RATE_SLEW_PER_SECOND = 0.05
SETTLE_SHARE, SETTLE_MIN_SECONDS, SETTLE_MAX_SECONDS, SETTLE_TAIL_SECONDS = 0.75, 4.0, 20.0, 2.0
INTERVALS_KEPT, INTERVAL_LIMIT_SECONDS = 5, 120.0
STEP_SECONDS = 0.1                 # die Uhr rechnet in so kleinen Schritten weiter, auch wenn lange niemand nach ihr gefragt hat
HISTORY_SECONDS = 300.0            # so weit zurueck reicht der Verlauf fuer die Anzeige
SETTLED_SECONDS = 0.15


def layer_starts(durations):
    """Beginn jeder Schicht auf der Uhr: aufsummierte gerechnete Dauer, ein Wert mehr als Schichten."""
    starts, total = [0.0], 0.0
    for seconds in durations:
        total += max(seconds, 0.05); starts.append(total)
    return starts


def layer_at(starts, print_time):
    """Nummer (ab 0) der Schicht, in der print_time liegt."""
    low, high = 0, len(starts) - 2
    while low < high:
        middle = (low + high + 1) // 2
        if starts[middle] <= print_time: low = middle
        else: high = middle - 1
    return low


def _settle_time_left(clock, now):
    return max(SETTLE_TAIL_SECONDS, clock["settle_until"] - now) if clock.get("settle_until") else TIME_CONSTANT_SECONDS


def run(clock, now):
    """Uhr bis now weiterlaufen lassen, mit dem zuletzt gemeldeten Stand."""
    report, starts = clock["report"], clock["starts"]
    elapsed = max(0.0, now - clock["updated"]); clock["updated"] = now
    # Duesen- oder Filamentwechsel mitten im Druck (hold): Der Drucker druckt nicht, die Uhr steht.
    if report["state"] != "RUNNING" or report.get("hold") or not elapsed:
        if report["state"] != "RUNNING" or report.get("hold"): clock["rate"] = 0.0
        return
    layer_count, speed = len(starts) - 1, report["speed"] / 100.0
    next_layer_start = starts[min(report["layer"], layer_count)]
    while elapsed > 1e-9:
        step = min(STEP_SECONDS, elapsed); elapsed -= step
        # Wie stark die Uhr gerade schneller oder langsamer laufen soll (Anteil vom Tempo, + = bremsen): die Abweichung
        # verteilt auf die Aufholzeit, hoechstens MAX_RATE_CHANGE - und nie mehr, als sich bis zum Ende der Korrektur
        # wieder sanft abbauen laesst (Wurzel aus 2 x Aenderungstempo x Rest).
        pending = clock["pending"]; size = abs(pending)
        wanted = math.copysign(min(MAX_RATE_CHANGE, size / _settle_time_left(clock, now - elapsed), math.sqrt(2 * RATE_SLEW_PER_SECOND * size)), pending) if size else 0.0
        slew = RATE_SLEW_PER_SECOND * step
        adjustment = clock["adjustment"] = 0.0 if size == 0 else max(clock["adjustment"] - slew, min(clock["adjustment"] + slew, wanted))
        rate = 1.0 - adjustment
        # Zu weit voraus: nicht langsam auskriechen, sondern zuegig anhalten. Bis kurz vor STOP_LEAD_SECONDS laeuft die
        # Uhr normal, auf der letzten halben Sekunde bremst sie auf null und steht, bis der Drucker die naechste Schicht meldet.
        lead = clock["print_time"] - next_layer_start
        if lead > STOP_LEAD_SECONDS - 0.5: rate *= max(0.0, (STOP_LEAD_SECONDS - lead) / 0.5)
        clock["rate"] = rate
        clock["print_time"] = min(starts[layer_count] * 0.99999, clock["print_time"] + step * speed * rate)
        consumed = step * speed * adjustment
        clock["pending"] = 0.0 if abs(consumed) >= abs(pending) else pending - consumed


def _record(clock, now, shown, report):
    """Fuer die Anzeige mitschreiben: was ausgeglichen wird, und wann eine Marke, ein Schichtwechsel oder ein Neustellen kam."""
    mark = report.get("mark"); mark_key = (mark["layer"], mark["fraction"]) if mark else None
    if mark_key and mark_key != clock.get("seen_mark"):
        clock["events"].append((now, "mark")); stats = clock["stats"]
        stats["marks"] += 1; stats["sum"] += abs(shown); stats["largest"] = max(stats["largest"], abs(shown))
        clock["last_mark"] = {"t": now, "layer": mark["layer"], "fraction": mark["fraction"], "deviation": shown,
                              "settled_after": 0.0 if abs(shown) < SETTLED_SECONDS else None}
    clock["seen_mark"] = mark_key
    if report["layer"] != clock.get("seen_layer"):
        clock["events"].append((now, "layer")); clock["seen_layer"] = report["layer"]
    if abs(shown) > HARD_RESET_SECONDS and not report.get("hold"):
        clock["events"].append((now, "reset")); clock["stats"]["resets"] += 1
    clock["samples"].append((now, shown))
    for name in ("samples", "events"):
        entries = clock[name]
        while entries and now - entries[0][0] > HISTORY_SECONDS: entries.pop(0)


def sync(clock, now, report, durations, durations_key):
    """Meldung des Druckers einarbeiten. Gibt die Uhr zurueck (None, solange es keine gibt) und, falls gerade ein neuer
    Messpunkt ausgewertet wurde, was dort gemessen wurde (sonst None).

    report: state, layer (1-basiert, wie der Drucker meldet), elapsed (reine Druckzeit seit Schichtbeginn oder None),
    speed (Prozent), hold (Grund einer Unterbrechung oder None), mark ({layer, fraction, age_s} oder None)
    durations: gerechnete Dauer jeder Schicht in Sekunden bei 100 % Tempo; durations_key aendert sich, wenn sie sich aendern."""
    if not durations or not report.get("layer") or report["layer"] < 1 or report["state"] == "FINISH":
        return None, None
    if report["state"] != "RUNNING":                      # Pause: Uhr steht
        if clock:
            clock["report"] = dict(report); run(clock, now); clock["held_layer"] = report["layer"]
        return clock, None
    # Beginn der Schicht unbekannt (mitten im Druck eingestiegen): Die Uhr startet dann an der ersten Fortschrittsmarke
    # dieser Schicht, spaetestens am naechsten Schichtwechsel.
    if report.get("elapsed") is None and not report.get("mark"):
        return None, None
    if clock and clock["key"] != durations_key:
        # Die Gewichte haben sich geaendert, also die Dauer der Schichten: Die Stelle im Druck bleibt erhalten.
        old = clock["starts"]; index = layer_at(old, clock["print_time"])
        fraction = (clock["print_time"] - old[index]) / (old[index + 1] - old[index])
        new = layer_starts(durations)
        if len(new) == len(old):
            clock["print_time"] = new[index] + fraction * (new[index + 1] - new[index]); clock["starts"], clock["key"] = new, durations_key
        else:
            clock = None                                   # andere Druckdatei
    starts = clock["starts"] if clock else layer_starts(durations)
    layer_count = len(starts) - 1; index = min(report["layer"] - 1, layer_count - 1)
    # Wo die Uhr stehen sollte. Wichtig: Der Drucker meldet noch diese Schicht, also ist er hoechstens an deren Ende.
    # Dauert eine Schicht viel laenger als berechnet, darf der Sollwert nicht mit der verstrichenen Zeit in die naechsten
    # Schichten weiterlaufen. Hat der Drucker in dieser Schicht schon eine Fortschrittsmarke erreicht, gilt sie als
    # Ausgangspunkt statt des Schichtbeginns: Dort stand der Drucker sicher, gerechnet wird nur die Zeit seitdem.
    span, speed = starts[index + 1] - starts[index], report["speed"] / 100.0
    mark = report.get("mark")
    reckoned = mark["fraction"] * span + (mark["age_s"] + REPORT_LAG_SECONDS) * speed if mark else ((report.get("elapsed") or 0.0) + REPORT_LAG_SECONDS) * speed
    target = max(0.0, min(starts[index + 1], starts[index] + reckoned))
    if not clock:
        return {"print_time": target, "updated": now, "pending": 0.0, "adjustment": 0.0, "rate": 1.0, "key": durations_key, "starts": starts,
                "report": dict(report), "held_back": 0.0, "reset_count": 0, "samples": [], "events": [],
                "stats": {"marks": 0, "sum": 0.0, "largest": 0.0, "resets": 0}}, None
    run(clock, now)                                        # erst mit dem bisherigen Stand bis jetzt laufen, dann die neue Meldung
    clock["report"] = dict(report)
    if clock.get("held_layer") is not None:                # nach einer Pause: erst ab der naechsten Schicht wieder
        if clock["held_layer"] == report["layer"]: return clock, None
        clock["held_layer"] = None; clock["print_time"] = target; clock["pending"] = 0.0; clock["adjustment"] = 0.0; clock["reset_count"] += 1
        return clock, None
    deviation = clock["print_time"] - target
    # neuer Messpunkt? Dann festhalten, welcher Teil der Abweichung bis zum naechsten stehen bleibt
    point_key = ("m", mark["layer"], mark["fraction"]) if mark else ("l", report["layer"])
    measured = None
    if clock.get("point_key") != point_key:
        if clock.get("point_time") is not None and now - clock["point_time"] < INTERVAL_LIMIT_SECONDS:
            clock["intervals"] = (clock.get("intervals", []) + [now - clock["point_time"]])[-INTERVALS_KEPT:]
        clock["point_time"] = now
        intervals = clock.get("intervals") or []
        usual = sum(intervals) / len(intervals) if intervals else SETTLE_MIN_SECONDS / SETTLE_SHARE
        clock["settle_until"] = now + max(SETTLE_MIN_SECONDS, min(SETTLE_MAX_SECONDS, SETTLE_SHARE * usual))
        previous = clock.get("point_deviation")
        same_direction_twice = previous is not None and deviation * previous > 0 and abs(deviation) > SAME_DIRECTION_SECONDS and abs(previous) > SAME_DIRECTION_SECONDS
        clock["point_deviation"] = deviation; clock["point_key"] = point_key
        clock["held_back"] = 0.0 if same_direction_twice else math.copysign(min(abs(deviation) * HELD_SHARE, HELD_MAX_SECONDS), deviation)
        measured = {"kind": "mark" if mark else "layer", "layer": report["layer"], "fraction": mark["fraction"] if mark else 0.0,
                    "deviation": round(deviation, 3), "held_back": round(clock["held_back"], 3)}
    _record(clock, now, deviation - clock["held_back"], report)
    # Waehrend einer Unterbrechung steht der Drucker genau am Sollwert: die Uhr dorthin stellen, statt die Abweichung
    # erst nach dem Wechsel abzubauen. War sie voraus, bleibt sie stehen, bis der Drucker aufholt.
    if report.get("hold"):
        clock["held_back"] = 0.0
        if deviation < 0: clock["print_time"] = target; clock["reset_count"] += 1
        clock["pending"] = max(0.0, deviation)
    elif abs(deviation) > HARD_RESET_SECONDS:              # weit daneben: neu stellen
        clock["print_time"] = target; clock["pending"] = 0.0; clock["held_back"] = 0.0; clock["adjustment"] = 0.0; clock["reset_count"] += 1
    else:
        clock["pending"] = deviation - clock["held_back"]
    last_mark = clock.get("last_mark")
    if last_mark and last_mark["settled_after"] is None and abs(clock["pending"]) < SETTLED_SECONDS:
        last_mark["settled_after"] = now - last_mark["t"]
    return clock, measured


def position(clock, now):
    """Fuer die Seite: wo die Uhr jetzt steht und wie schnell sie laeuft. Die Seite zaehlt von hier aus von Bild zu Bild
    weiter, bis der naechste Stand kommt. layer ab 0; span und next_span sind die gerechneten Dauern dieser und der
    naechsten Schicht; rate ist gerechnete Druckzeit je echter Sekunde (0, wenn die Uhr steht)."""
    run(clock, now)
    starts, report = clock["starts"], clock["report"]
    index = layer_at(starts, clock["print_time"]); span = starts[index + 1] - starts[index]
    running = report["state"] == "RUNNING" and not report.get("hold")
    return {"layer": index, "fraction": round(max(0.0, min(0.99999, (clock["print_time"] - starts[index]) / span)), 6),
            "span": round(span, 3), "next_span": round(starts[index + 2] - starts[index + 1], 3) if index + 2 < len(starts) else None,
            "rate": round(report["speed"] / 100.0 * clock["rate"], 5) if running else 0.0, "resets": clock["reset_count"]}


def details(clock, now):
    """Fuer die Anzeige der Uhr: was sie gerade tut, die letzte Marke, Zaehler seit Druckbeginn und der Verlauf."""
    run(clock, now)
    report, pending, stats, last_mark = clock["report"], clock["pending"], clock["stats"], clock.get("last_mark")
    running = report["state"] == "RUNNING"
    settle = 0.0 if abs(pending) < SETTLED_SECONDS else max(abs(pending) / MAX_RATE_CHANGE, _settle_time_left(clock, now))
    mark = report.get("mark")
    return {"running": running, "hold": report.get("hold"), "pending": round(pending, 2), "held_back": round(clock.get("held_back", 0.0), 2),
            "rate": round(clock["rate"], 3), "settle_s": round(settle, 1),
            "source": {"kind": "mark", "age_s": mark["age_s"]} if mark else {"kind": "layer", "age_s": max(0.0, report.get("elapsed") or 0.0)},
            "last_mark": None if not last_mark else {"layer": last_mark["layer"], "fraction": last_mark["fraction"], "deviation": round(last_mark["deviation"], 2),
                                                     "age_s": round(now - last_mark["t"], 1), "settled_after": None if last_mark["settled_after"] is None else round(last_mark["settled_after"], 1)},
            "stats": {"marks": stats["marks"], "mean": round(stats["sum"] / stats["marks"], 2) if stats["marks"] else None, "largest": round(stats["largest"], 2), "resets": stats["resets"]},
            "samples": [[round(now - t, 1), round(value, 2)] for t, value in clock["samples"]],
            "events": [[round(now - t, 1), kind] for t, kind in clock["events"]], "window_s": HISTORY_SECONDS}
