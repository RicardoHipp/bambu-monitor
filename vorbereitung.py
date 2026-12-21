"""Vorbereitung eines Drucks: Wie lange dauert es noch bis zur ersten Schicht?

Vor dem Drucken arbeitet der Drucker eine Reihe von Schritten ab: Referenzfahrt, Bett vorheizen, Duese reinigen,
Bett-Nivellierung, bei Druckern mit Duesenmagazin der Duesenversatz und so weiter. Welche Schritte anstehen, meldet er
zu Beginn als Liste (Feld "stg"), den laufenden Schritt fortlaufend ("stg_cur"). Wie lange sie dauern, sagt er nicht,
und seine eigene Restzeit steht waehrend der Vorbereitung still.

Deshalb wird je Drucker gelernt, wie lange jeder Schritt bisher gedauert hat. Die Vorbereitung ist dann die Summe der
angekuendigten Schritte. Fest eingetragen ist nichts: Ein Drucker ohne Duesenmagazin kuendigt den Duesenversatz nie an,
also kommt er in der Rechnung nicht vor; ein Schritt, den dieses Programm nicht kennt, wird ueber seine Nummer genauso
gelernt wie jeder andere.

Manche Schritte haengen davon ab, wie viele Duesen der Druck benutzt (Duesenversatz kalibrieren: mit einer Duese rund
10 s, mit zwei schon Minuten). Das wird nicht vorgegeben, sondern an den Messungen erkannt: Erklaert die Zahl der Duesen
die Dauer eines Schritts deutlich besser als ein fester Wert, wird er je Duese gerechnet.

Vor dem 21.12.2026 kam der Rest der Vorbereitung allein aus der Angabe des Slicers (seine Gesamtzeit minus seine
Druckzeit, immer etwa 6 bis 7 Minuten), egal was der Drucker vorhatte.
"""
import json, re, statistics, zlib

KEEP = 20                    # so viele Messungen je Schritt bleiben (die juengsten)
FIT_GAIN = 0.5               # ab so viel weniger Streuung gilt "haengt von der Zahl der Duesen ab"


def stage_seconds(observations, nozzle_count):
    """Erwartete Dauer eines Schritts in Sekunden, oder None ohne Messung. observations: [[Sekunden, Zahl der Duesen], ...]"""
    if not observations:
        return None
    durations = [seconds for seconds, _ in observations]
    typical = statistics.median(durations)
    with_count = [(count, seconds) for seconds, count in observations if count]
    if nozzle_count and len({count for count, _ in with_count}) >= 2:
        # Gerade durch die Messungen: Dauer = Grundzeit + Zeit je Duese
        mean_count = sum(count for count, _ in with_count) / len(with_count); mean_seconds = sum(seconds for _, seconds in with_count) / len(with_count)
        spread = sum((count - mean_count) ** 2 for count, _ in with_count)
        slope = sum((count - mean_count) * (seconds - mean_seconds) for count, seconds in with_count) / spread
        base = mean_seconds - slope * mean_count
        error_fixed = sum((seconds - mean_seconds) ** 2 for _, seconds in with_count)
        error_line = sum((seconds - base - slope * count) ** 2 for count, seconds in with_count)
        if slope > 0 and error_fixed > 0 and error_line <= (1 - FIT_GAIN) * error_fixed:
            return max(1.0, base + slope * nozzle_count)
    return typical


def add(memory, steps, nozzle_count):
    """Gemessene Schritte einer Vorbereitung ins Gedaechtnis eines Druckers aufnehmen. steps: [(Nummer, Sekunden), ...]"""
    for stage, seconds in steps:
        entries = memory.setdefault(str(stage), [])
        entries.append([round(seconds, 1), nozzle_count]); del entries[:-KEEP]


def remaining(memory, stages, current, seconds_in_current, nozzle_count):
    """Rest der Vorbereitung in Sekunden und die Nummern der Schritte, fuer die es noch keine Messung gibt.
    stages: die vom Drucker angekuendigten Schritte in ihrer Reihenfolge; current: der laufende (None vor dem ersten)."""
    if not stages:
        return None, []
    position = stages.index(current) if current in stages else -1
    total, unknown = 0.0, []
    for index, stage in enumerate(stages):
        if index < position:
            continue
        expected = stage_seconds(memory.get(str(stage)) or [], nozzle_count)
        if expected is None:
            unknown.append(stage); continue
        # der laufende Schritt: was davon schon vergangen ist, abziehen; dauert er laenger als erwartet, bleibt nichts
        total += max(0.0, expected - seconds_in_current) if index == position else expected
    return total, unknown


def nozzle_count(gcode_head):
    """Zahl der verschiedenen Duesen, die ein Druck benutzt, aus dem Kopf der Druckdatei: die benutzten Filamente
    ("; filament: 2,4,6,8,9") und ihre Zuordnung zu den Plaetzen im Duesenmagazin ("; filament_nozzle_map = ...").
    Ohne Zuordnung (Drucker mit einer Duese) 1; laesst sich nichts lesen, None."""
    used = re.search(r"^; filament: ([\d,]+)", gcode_head, re.M)
    if not used:
        return None
    filaments = [int(number) for number in used.group(1).split(",") if number]
    mapping = re.search(r"^; filament_nozzle_map = ([\d,]+)", gcode_head, re.M)
    if not mapping:
        return 1
    slots = [int(number) for number in mapping.group(1).split(",") if number]
    return len({slots[number - 1] for number in filaments if 1 <= number <= len(slots)}) or 1


def messages(path):
    """Die Meldungen einer Aufzeichnung der Reihe nach (messages.jsonl.gz), auch wenn die Datei aus mehreren gzip-Teilen
    besteht oder am Ende abgeschnitten ist."""
    with open(path, "rb") as file:
        raw = file.read()
    position = 0
    for start in (match.start() for match in re.finditer(b"\x1f\x8b\x08", raw)):
        if start < position:
            continue
        decoder = zlib.decompressobj(31)
        try:
            data = decoder.decompress(raw[start:])
        except zlib.error:
            continue
        position = len(raw) - len(decoder.unused_data) if decoder.eof else start + 1
        for line in data.decode("utf-8", "replace").split("\n"):
            if line.startswith('{"t"'):
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                yield entry["t"], entry["m"]


class Tracker:
    """Schreibt mit, wie lange die Schritte einer Vorbereitung dauern. feed() bei jeder Meldung; ist die Vorbereitung
    zu Ende, liefert es einmal die Liste [(Nummer, Sekunden), ...] der vollstaendig gemessenen Schritte."""

    def __init__(self, started_at, witnessed_start):
        self.stage, self.since, self.steps = None, started_at, []
        self.clean = witnessed_start           # der laufende Schritt wurde von Anfang an und ohne Pause gesehen
        self.seen, self.finished = False, False

    def feed(self, now, stage, state, printing):
        if self.finished:
            return None
        if not self.seen:                      # erste Meldung: Der Schritt laeuft schon; sein Beginn gilt nur, wenn der Auftrag gerade anlief
            self.seen, self.stage = True, stage
        if state == "PAUSE":
            self.clean = False
        if printing or stage != self.stage:
            if self.clean:
                self.steps.append((self.stage if self.stage is not None else -1, now - self.since))
            self.stage, self.since, self.clean = stage, now, state != "PAUSE"
        if printing:
            self.finished = True
            return self.steps
        return None


def from_recording(path):
    """Die Schritte der Vorbereitung aus einer Aufzeichnung: [(Nummer, Sekunden), ...]. Leer, wenn die Aufzeichnung erst
    nach dem Beginn des Auftrags einsetzt (dann fehlt, wann der erste Schritt begann) oder der Druck nie begonnen hat."""
    state, tracker = {}, None
    for now, message in messages(path):
        report = message.get("print") or {}
        for field in ("stg_cur", "gcode_state", "layer_num"):
            if field in report:
                state[field] = report[field]
        if "gcode_state" not in state:
            continue
        try:
            stage = int(state.get("stg_cur"))
        except (TypeError, ValueError):
            stage = None
        printing = isinstance(state.get("layer_num"), int) and state["layer_num"] >= 1 and state["gcode_state"] == "RUNNING" and stage in (0, None)
        if tracker is None:
            if printing:
                return []                       # Aufzeichnung beginnt mitten im Druck
            # von Anfang an gesehen, wenn der Auftrag hier gerade erst anlaeuft
            tracker = Tracker(now, state["gcode_state"] in ("PREPARE", "SLICING") or stage in (-1, 255, None, 13))
        steps = tracker.feed(now, stage, state["gcode_state"], printing)
        if steps is not None:
            return steps
    return []
