"""Bereitet die Statusmeldung des Druckers in lesbare, gruppierte Angaben auf.

build(print_state, info) -> [{"title": str, "rows": [[Bezeichnung, Wert], ...], "tables": [{"title", "head", "rows"}]}]
Nur Felder, deren Bedeutung klar ist; alles andere steht unveraendert in den Rohdaten.
Tabellenzellen der Form "#RRGGBB" zeigt die Seite als Farbfeld.
"""

STATE = {"RUNNING": "Druckt", "PAUSE": "Pausiert", "FINISH": "Fertig", "IDLE": "Bereit", "FAILED": "Fehler",
         "PREPARE": "Bereitet vor", "SLICING": "Slicing"}
SPEED = {1: "Leise", 2: "Standard", 3: "Sport", 4: "Ludicrous"}


# Schritt-Codes des Druckers (Feld stg_cur, geplante Reihenfolge in stg).
# Namen uebersetzt aus Bambu Studio (src/slic3r/GUI/DeviceManager.cpp, Stand 16.12.2026, Codes 0-77).
STAGES = {
    0: "Druckt", 1: "Bett-Nivellierung", 2: "Druckbett vorheizen", 3: "Schwingungskompensation", 4: "Filament wechseln",
    5: "Pause (M400)", 6: "Pause: Filament leer", 7: "Düse aufheizen", 8: "Dynamischen Fluss kalibrieren",
    9: "Druckbett scannen", 10: "Erste Schicht prüfen", 11: "Druckplattentyp erkennen", 12: "Micro-Lidar kalibrieren",
    13: "Referenzfahrt Druckkopf", 14: "Düsenspitze reinigen", 15: "Extrudertemperatur prüfen", 16: "Pausiert (Benutzer)",
    17: "Pause: Frontabdeckung abgefallen", 18: "Micro-Lidar kalibrieren", 19: "Flussrate kalibrieren",
    20: "Pause: Störung Düsentemperatur", 21: "Pause: Störung Betttemperatur", 22: "Filament entladen",
    23: "Pause: Schrittverlust", 24: "Filament laden", 25: "Motorgeräusch-Unterdrückung", 26: "Pause: AMS offline",
    27: "Pause: Hotend-Lüfter zu langsam", 28: "Pause: Problem Kammertemperatur", 29: "Kammer abkühlen",
    30: "Pause (G-Code des Benutzers)", 31: "Motorgeräusch-Vorführung", 32: "Pause: Düse verklumpt",
    33: "Pause: Schneider-Fehler", 34: "Pause: Fehler erste Schicht", 35: "Pause: Düse verstopft",
    36: "Bewegungsgenauigkeit messen", 37: "Bewegungsgenauigkeit verbessern", 38: "Bewegungsgenauigkeit messen",
    39: "Düsenversatz kalibrieren", 40: "Bett-Nivellierung bei hoher Temperatur", 41: "Prüfung: Schnellspannhebel",
    42: "Prüfung: Tür und obere Abdeckung", 43: "Laser kalibrieren", 44: "Prüfung: Plattform",
    45: "Position der BirdsEye-Kamera bestätigen", 46: "BirdsEye-Kamera kalibrieren", 47: "Bett-Nivellierung, Phase 1",
    48: "Bett-Nivellierung, Phase 2", 49: "Kammer aufheizen", 50: "Betttemperatur anpassen", 51: "Kalibrierlinien drucken",
    52: "Prüfung: Material", 53: "Liveview-Kamera kalibrieren", 54: "Warten auf Zieltemperatur des Druckbetts",
    55: "Prüfung: Materialposition", 56: "Versatz des Schneidmoduls kalibrieren", 57: "Oberfläche vermessen",
    58: "Thermische Vorbereitung für die erste Schicht", 59: "Referenzfahrt Klingenhalter", 60: "Kameraversatz kalibrieren",
    61: "Position des Klingenhalters kalibrieren", 62: "Hotend-Wechsel testen", 63: "Warten auf gleichmäßige Kammertemperatur",
    64: "Hotend vorbereiten", 65: "Erkennungsposition für Düsenverklumpung kalibrieren", 66: "Kammerluft reinigen",
    67: "Drehachse vermessen", 68: "Druckkopf fährt über den Abwurfschacht", 69: "Düse abkühlen",
    70: "Druckkopf fährt zur Bettmitte", 71: "Aktive Bogenanpassung", 72: "Hotend-Typ erkennen",
    73: "Ausrichtung der Druckplatte prüfen", 74: "Druckbett-Oberfläche auf Fremdkörper prüfen",
    75: "Druckbett-Unterseite auf Fremdkörper prüfen", 76: "Vorab-Extrusion vor dem Druck", 77: "AMS vorbereiten",
    # Nicht in Bambus Liste. Die Home-Assistant-Integration ha-bambulab fuehrt den Code als "heatbed_stabilizing"
    # (nur H3C); das deckt sich mit der eigenen Beobachtung am H3C vom 18.12.2026.
    82: "Druckbett stabilisieren",
}


def stage(print_state):
    """Aktueller Schritt und die geplanten Vorbereitungsschritte mit Zustand (fertig / aktiv / offen)."""
    current, planned, gcode_state = (_i(print_state.get("stg_cur")),
                                     [code for code in (print_state.get("stg") or []) if isinstance(code, int)],
                                     print_state.get("gcode_state"))
    stage_name = lambda code: STAGES.get(code, f"Schritt {code} (unbekannt)")
    if gcode_state not in ("RUNNING", "PAUSE", "PREPARE") or current is None or current < 0 or current == 255:
        return {"name": None, "preparing": False, "steps": []}
    started = (_i(print_state.get("layer_num")) or 0) >= 1      # nach dem ersten Layer ist die Vorbereitung vorbei,
    position = planned.index(current) if current in planned and not started else None   # ein Filamentwechsel im Druck zaehlt nicht dazu
    printing = current == 0 or started
    steps = [{"code": code, "name": stage_name(code),
              "state": "done" if printing or (position is not None and i < position) else "active" if i == position else "open"}
             for i, code in enumerate(planned)]
    return {"name": stage_name(current), "code": current, "preparing": not printing and gcode_state != "PAUSE" or (position is not None),
            "steps": steps, "pos": None if position is None else position + 1, "total": len(planned)}


def _i(value, default=None):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _temp2(packed):
    """Gepackte Temperatur: untere 16 Bit Ist, obere 16 Bit Soll."""
    packed = _i(packed)
    if packed is None:
        return None, None
    return packed & 0xFFFF, packed >> 16


# ---------------------------------------------------------------------------------------------------------------
# UNGETESTET (Anpassung 4 von 7 für andere Modelle, 19.12.2026): Modell aus der Versionsauskunft des Druckers.
# Nur nach dem Quelltext von ha-bambulab (pybambu/utils.py, get_printer_type) gebaut, an keinem anderen Drucker als
# dem H3C ausprobiert. Der Drucker nennt sein Modell in "product_name" einer seiner Baugruppen; fehlt das, wird aus
# Hardwarestand und Projektkürzel der Hauptplatine geschlossen. Nötig, wenn der Drucker von Hand eingetragen ist
# (ohne Bambu-Konto kennen wir das Modell sonst nicht).
# ---------------------------------------------------------------------------------------------------------------
_TYPE_NAMES = {"A1": "A1", "A1MINI": "A1MINI", "A2L": "A2L", "P1P": "P1P", "P1S": "P1S", "P2S": "P2S", "X1": "X1",
               "X1C": "X1C", "X1CARBON": "X1C", "X1-CARBON": "X1C", "X1E": "X1E", "X2D": "X2D", "H2C": "H2C", "H2D": "H2D",
               "H2DPRO": "H2DPRO", "H2S": "H2S", "H3C": "H3C", "P3C": "P3C"}
TYPE_LABEL = {"A1MINI": "A1 mini", "H2DPRO": "H2D Pro"}
NO_CHAMBER_SENSOR = {"A1", "A1MINI", "A2L", "P1P", "P1S"}       # melden für den Bauraum nur einen Scheinwert
NO_DOOR_SENSOR = {"A1", "A1MINI", "A2L", "P1P", "P1S"}
DOOR_IN_HOME_FLAG = {"X1", "X1C", "X1E"}                        # übrige Modelle mit Türfühler: Feld "stat"


def printer_type(info, name=""):
    """Kurzname des Modells (A1, A1MINI, P1P, P1S, P2S, X1C, X1E, H2D, H2S, H2C, H3C ...) oder "", wenn unbekannt.
    info: Antwort auf get_version, name: Modellname aus dem Bambu-Konto (falls vorhanden)."""
    modules = [module for module in ((info or {}).get("module") or []) if isinstance(module, dict)]
    for candidate in [module.get("product_name") for module in modules] + [name]:
        short = str(candidate or "").replace("Bambu Lab", "").replace(" ", "").upper()
        if short in _TYPE_NAMES:
            return _TYPE_NAMES[short]
    for module in modules:
        hardware, project = str(module.get("hw_ver") or ""), str(module.get("project_name") or "")
        if not hardware.startswith("AP0"):
            continue
        if hardware == "AP02": return "X1E"
        if project == "N1": return "A1MINI"
        if hardware == "AP04" and project == "C11": return "P1P"
        if hardware == "AP04" and project == "C12": return "P1S"
        if hardware == "AP05" and project == "N2S": return "A1"
        if hardware == "AP05" and project == "": return "X1C"
    return ""


def _active_extruder(print_state):
    """Eintrag des Extruders, der gerade druckt (device.extruder.info), oder None, wenn der Drucker das nicht meldet."""
    extruder_block = ((print_state.get("device") or {}).get("extruder") or {})
    entries = [entry for entry in extruder_block.get("info") or [] if isinstance(entry, dict)]
    if not entries:
        return None
    active_id = (_i(extruder_block.get("state"), 0) >> 4) & 0xF
    # UNGETESTET (Anpassung 6 von 7, 19.12.2026): Drucker mit zwei Düsen (H2D, H2C) melden während des Wechsels
    # "15" = keiner aktiv. Dann gilt der zuletzt aktive weiter, statt auf den ersten zu springen. Nach ha-bambulab
    # (pybambu/models.py); am H3C nie beobachtet, weil er nur einen Extruder hat.
    if active_id == 15:
        active_id = extruder_block.get("_zuletzt_aktiv", 0)
    else:
        extruder_block["_zuletzt_aktiv"] = active_id
    return next((entry for entry in entries if _i(entry.get("id"), -1) == active_id), entries[0])


def _nozzle_hours_text(print_seconds):
    """Druckzeit einer Düse aus dem Zähler "p_t" des Druckers.
    Der Zähler läuft in Sekunden, "c_t" zählt die Düsenwechsel – so liest es Bambu Studio (DevNozzleSystem.h:
    m_nozzle_print_time "seconds", m_nozzle_switch_count). Das Feld "wear" meldet der H3C immer mit 0."""
    if not isinstance(print_seconds, (int, float)):
        return "–"
    return f"{print_seconds / 3600:.1f}".replace(".", ",") + " h"


def nozzle_temp(print_state):
    """Temperatur der Düse, die gerade im Druckkopf sitzt: (Ist, Soll).
    Drucker mit Düsenwechsler (H3C) lassen "nozzle_temper" nach einem Wechsel auf dem Wert einer abgelegten Düse stehen;
    der richtige Wert steht gepackt beim aktiven Extruder unter device.extruder.info. Welcher Extruder aktiv ist, steht
    in device.extruder.state (Bits 4-7). Fehlt das alles (P1, A1, X1), gelten die alten Felder."""
    active = _active_extruder(print_state)
    if active is not None and active.get("temp") is not None:
        return _temp2(active.get("temp"))
    return _i(print_state.get("nozzle_temper")), _i(print_state.get("nozzle_target_temper"))


def _temp_txt(current, target):
    if current is None:
        return "–"
    return f"{current} °C" + (f" (Ziel {target} °C)" if target else "")


def _fan_text(level):
    level = _i(level)
    return "–" if level is None else f"{round(level / 15 * 100)} % (Stufe {level}/15)"


# Lüfter der Luftführung nach ihrer Nummer (Bambu Studio, DeviceCore/DevFan.h und Widgets/FanControl.cpp). In der Kennung
# eines Teils stehen die unteren 4 Bit für die Art (0 = Lüfter, 1 = Klappe), die Bits darüber für die Nummer.
AIR_FANS = {0: "Hotend", 1: "Bauteil", 2: "Hilfslüfter", 3: "Abluft", 4: "Hotend 2", 5: "Elektronik", 6: "Umluft (Heizen)", 10: "Hilfslüfter 2"}
AIR_DOORS = {0: "Kammerklappe", 1: "Umluftklappe", 2: "Deckelklappe"}
AIR_MODES = {0: "Kühlen", 1: "Heizen", 2: "Abluft", 3: "Starkes Kühlen"}


EXTERNAL = 254 * 256      # Kennung der externen Spule (nicht im Filamentwechsler)


def trays(print_state):
    """Alle Fächer des Filamentwechslers, auch leere, dazu die externe Spule, falls der Drucker sie meldet.
    slot: Beschriftung (bei einer Einheit 1, 2, 3 ...; bei mehreren A1, A2 ... B1 ...), code: Einheit * 256 + Fach."""
    slots = []
    units = (print_state.get("ams") or {}).get("ams") or []
    for unit_index, unit in enumerate(units):
        for tray in unit.get("tray") or []:
            tray_id = _i(tray.get("id")) or 0
            label = str(tray_id + 1) if len(units) == 1 else f"{chr(65 + unit_index)}{tray_id + 1}"
            entry = {"slot": label, "code": (_i(unit.get("id")) or 0) * 256 + tray_id, "empty": not tray.get("tray_type")}
            if not entry["empty"]:
                entry.update(type=tray.get("tray_sub_brands") or tray.get("tray_type"),
                             color="#" + str(tray.get("tray_color", "888888"))[:6], remain=tray.get("remain"))
            slots.append(entry)
    external = print_state.get("vt_tray")
    if isinstance(external, dict) and external.get("tray_type"):
        slots.append({"slot": "Ext", "code": EXTERNAL, "empty": False, "type": external.get("tray_sub_brands") or external.get("tray_type"),
                    "color": "#" + str(external.get("tray_color", "888888"))[:6], "remain": external.get("remain", -1)})
    # Drucker mit Düsenwechsler (H3C): jede Düse im Magazin meldet ihre eigene Temperatur. Zugeordnet wird über "snow"
    # (Kennung des Fachs, dessen Filament in der Düse steckt). Düsen ohne Filament gehören zu keinem Fach; sie werden
    # dem Fach mit derselben Platznummer (addr_id) zugeschlagen, wenn das noch keine Düse hat. Die Düse im Druckkopf
    # meldet Ist und Soll gepackt in einer Zahl. P1, A1 und X1 melden nichts davon - dann bleibt das weg.
    nozzles = [nozzle for nozzle in (((print_state.get("device") or {}).get("nozzle") or {}).get("info") or []) if isinstance(nozzle, dict) and nozzle.get("temp") is not None]
    by_code = {slot["code"]: slot for slot in slots}
    unassigned = []
    for nozzle in nozzles:
        slot = by_code.get(_i(nozzle.get("snow")))
        if slot is not None and "nozzle_temp" not in slot:
            slot["nozzle_temp"], slot["nozzle_target"] = _temp2(nozzle.get("temp")); slot["nozzle_type"] = nozzle.get("type")
        else:
            unassigned.append(nozzle)
    for nozzle in unassigned:
        address = _i(nozzle.get("addr_id"), -1)
        if len(units) == 1 and 0 <= address < len(slots) and slots[address]["slot"] != "Ext" and "nozzle_temp" not in slots[address]:
            slots[address]["nozzle_temp"], slots[address]["nozzle_target"] = _temp2(nozzle.get("temp")); slots[address]["nozzle_type"] = nozzle.get("type")
    return slots


def status(print_state, model_code=""):
    """Kurzübersicht für die Statuskarten: Lüfter und Klappen in Prozent, Betriebsart der Luftführung, Filament in der
    Düse, Tempostufe, Düse, Licht, WLAN, Feuchte der Filamentfächer. Fehlendes bleibt weg."""
    device = print_state.get("device") or {}
    result = {"fans": [], "doors": []}
    airduct = device.get("airduct") or {}
    listed_fans = set()
    for part in airduct.get("parts") or []:
        part_id, state = _i(part.get("id")), _i(part.get("state"))
        if part_id is None or state is None:
            continue
        kind, number = part_id & 0xF, part_id >> 4
        percent = state & 0xFF
        if kind == 1:
            result["doors"].append({"name": AIR_DOORS.get(number, f"Klappe {number}"), "pct": percent})
        else:
            result["fans"].append({"name": AIR_FANS.get(number, f"Lüfter {number}"), "pct": percent}); listed_fans.add(number)
    # ältere Felder (Stufen 0 bis 15), falls die Luftführung sie nicht schon liefert
    for number, key in ((1, "cooling_fan_speed"), (2, "big_fan1_speed"), (3, "big_fan2_speed"), (0, "heatbreak_fan_speed")):
        level = _i(print_state.get(key))
        if level is not None and number not in listed_fans:
            result["fans"].append({"name": AIR_FANS[number], "pct": round(level / 15 * 100)})
    result["fans"].sort(key=lambda fan: list(AIR_FANS.values()).index(fan["name"]) if fan["name"] in AIR_FANS.values() else 99)
    if "modeCur" in airduct:
        result["air_mode"] = AIR_MODES.get(_i(airduct.get("modeCur")), f'Betriebsart {airduct.get("modeCur")}')
    # Filament in der Düse: Kennung = Einheit * 256 + Fach (wie bei "mapping"); 255 im Fach heißt keines geladen
    extruder = _active_extruder(print_state) or {}
    code = _i(extruder.get("snow"))
    if code is not None:
        result["loaded"] = None if (code & 0xFF) == 0xFF else code
    else:
        # Aeltere Modelle (X1, P1, A1) nennen das aktive Fach als laufende Nummer in ams.tray_now:
        # 0-3 = erste Einheit, 4-7 = zweite usw.; 254 = externe Spule; 255 = nichts geladen.
        tray_now = _i((print_state.get("ams") or {}).get("tray_now"))
        if tray_now is not None:
            # UNGETESTET (Anpassung 5 von 7, 19.12.2026): Die Filamenteinheit "AMS HT" hat eigene Nummern ab 128 und
            # nur ein Fach; dort ist tray_now die Nummer der Einheit selbst (ha-bambulab: ab 80). Vorher wurde auch
            # sie durch 4 geteilt und zeigte auf ein Fach, das es nicht gibt.
            result["loaded"] = (None if tray_now == 255 else EXTERNAL if tray_now == 254 else tray_now * 256 if tray_now >= 80
                             else (tray_now // 4) * 256 + tray_now % 4)
    speed_level = _i(print_state.get("spd_lvl"))
    if speed_level:
        result["speed"] = f'{SPEED.get(speed_level, speed_level)} ({_i(print_state.get("spd_mag")) or 100} %)'
    if print_state.get("nozzle_type") or print_state.get("nozzle_diameter"):
        result["nozzle"] = " · ".join(str(piece) for piece in (
            print_state.get("nozzle_type"), (str(print_state.get("nozzle_diameter")) + " mm") if print_state.get("nozzle_diameter") else None) if piece)
    for light in print_state.get("lights_report") or []:
        if light.get("node") == "chamber_light":
            result["light"] = {"on": "an", "off": "aus", "flashing": "blinkt"}.get(light.get("mode"), str(light.get("mode")))
    if print_state.get("wifi_signal"):
        result["wifi"] = str(print_state.get("wifi_signal"))
    # Tür: Bit 23 der Zustandszahl "stat" (Hexadezimaltext). Am H3C durch Öffnen und Schließen nachgeprüft:
    # 625A000 zu, 6A5A000 offen. Fehlt das Feld (P1, A1), bleibt die Angabe weg.
    # UNGETESTET (Anpassungen 1 und 2 von 7, 19.12.2026), nach ha-bambulab (pybambu/models.py):
    #   1. X1, X1C, X1E melden die Tür nicht in "stat", sondern in Bit 23 von "home_flag".
    #   2. A1, A1 mini, P1P, P1S haben keinen Türfühler: Dort bleibt die Angabe weg, auch wenn die Felder da sind.
    # Unbekanntes Modell (model_code leer): wie bisher über "stat" - so ist es am H3C nachgeprüft.
    try:
        if model_code in NO_DOOR_SENSOR:
            pass
        elif model_code in DOOR_IN_HOME_FLAG:
            if print_state.get("home_flag") is not None:
                result["door_open"] = bool(int(print_state["home_flag"]) & 0x800000)
        else:
            result["door_open"] = bool(int(str(print_state["stat"]), 16) & 0x800000)
    except (KeyError, ValueError, TypeError):
        pass
    humidity = []
    for unit in ((print_state.get("ams") or {}).get("ams") or []):
        zones = unit.get("zone_info") or []
        for zone_index, zone in enumerate(zones):
            if zone.get("humidity_raw") is not None:
                humidity.append({"name": f"Zone {zone_index + 1}" if len(zones) > 1 else "Fächer", "pct": _i(zone.get("humidity_raw")),
                            "slots": [int(slot) + 1 for slot in zone.get("zone_slots") or [] if isinstance(slot, int)]})
        if not zones and unit.get("humidity_raw") is not None:
            humidity.append({"name": "Fächer", "pct": _i(unit.get("humidity_raw")), "slots": []})
        elif not zones and unit.get("humidity") is not None:      # aeltere Firmware: nur eine Stufe von 1 bis 5 (5 = trocken)
            humidity.append({"name": "Fächer", "level": _i(unit.get("humidity")), "slots": []})
    result["humidity"] = humidity
    return result


def _gigabytes(kilobytes):
    kilobytes = _i(kilobytes)
    return "–" if kilobytes is None else f"{kilobytes / 1048576:.1f} GB"


def _ip_text(packed):
    packed = _i(packed)
    if not packed:
        return None
    return ".".join(str((packed >> shift) & 255) for shift in (0, 8, 16, 24))


def _yes_no(value):
    return "ja" if value in (True, "enable", "on", 1, "1") else "nein"


def _duration_text(minutes):
    minutes = _i(minutes)
    if minutes is None:
        return "–"
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


def build(print_state, info):
    device = print_state.get("device") or {}
    groups = []

    # ---- Druckauftrag
    rows = [
        ["Auftrag", print_state.get("subtask_name") or "–"],
        ["Status", STATE.get(print_state.get("gcode_state"), print_state.get("gcode_state") or "–")],
        ["Fortschritt", f'{print_state.get("mc_percent", "–")} %'],
        ["Schicht", f'{print_state.get("layer_num", "–")} von {print_state.get("total_layer_num", "–")}'],
        ["Restzeit", _duration_text(print_state.get("mc_remaining_time"))],
        ["Geschwindigkeit", f'{SPEED.get(_i(print_state.get("spd_lvl")), "–")} ({print_state.get("spd_mag", "–")} %)'],
        ["Gestartet über", {"cloud": "Bambu-Cloud", "local": "lokal", "idle": "–"}.get(print_state.get("print_type"), print_state.get("print_type") or "–")],
        ["Platte", f'{print_state.get("plate_idx", "–")} von {print_state.get("plate_cnt", "–")}'],
        ["Objekte auf der Platte", print_state.get("obj_num", "–")],
        ["G-Code-Datei", print_state.get("gcode_file") or "–"],
        ["Datei vorbereitet", f'{print_state.get("gcode_file_prepare_percent", "–")} %'],
        ["Düsentyp / Durchmesser", f'{print_state.get("nozzle_type", "–")} / {print_state.get("nozzle_diameter", "–")} mm'],
        ["Auftragsnummer", print_state.get("job_id") or "–"],
        ["Warteschlange", f'{print_state.get("queue_number", 0)} von {print_state.get("queue_total", 0)}'],
    ]
    groups.append({"title": "Druckauftrag", "rows": rows})

    # ---- Temperaturen
    bed_current, bed_target = _temp2((device.get("bed") or {}).get("info", {}).get("temp"))
    chamber_current, chamber_target = _temp2((device.get("ctc") or {}).get("info", {}).get("temp"))
    rows = [
        ["Aktive Düse", _temp_txt(*nozzle_temp(print_state))],
        ["Druckbett", _temp_txt(_i(print_state.get("bed_temper")) if print_state.get("bed_temper") is not None else bed_current,
                                _i(print_state.get("bed_target_temper")) if print_state.get("bed_target_temper") is not None else bed_target)],
        ["Kammer", _temp_txt(chamber_current, chamber_target)],
    ]
    for extruder in (device.get("extruder") or {}).get("info") or []:
        current, target = _temp2(extruder.get("temp"))
        rows.append([f'Extruder {extruder.get("id")}', _temp_txt(current, target)])
    # Düsen im Magazin, jede mit eigener Temperatur (nur Drucker mit Düsenwechsler)
    for slot in trays(print_state):
        if slot.get("nozzle_temp") is not None:
            name = "externe Spule" if slot["slot"] == "Ext" else f'Fach {slot["slot"]}'
            rows.append([f'Düse {name}' + (f' ({slot["nozzle_type"]})' if slot.get("nozzle_type") else ""),
                         _temp_txt(slot["nozzle_temp"], slot.get("nozzle_target"))])
    # Filamentwechsler: Temperatur je Zone
    for unit in (print_state.get("ams") or {}).get("ams") or []:
        for zone_index, zone in enumerate(unit.get("zone_info") or []):
            if zone.get("temp") is not None:
                rows.append([f'Filamentfächer, Zone {zone_index + 1}', f'{str(zone["temp"]).replace(".", ",")} °C'])
        if not unit.get("zone_info") and unit.get("temp") not in (None, ""):
            rows.append([f'Filamenteinheit {unit.get("id")}', f'{str(unit["temp"]).replace(".", ",")} °C'])
    groups.append({"title": "Temperaturen", "rows": rows})

    # ---- Luefter
    rows = [
        ["Bauteillüfter", _fan_text(print_state.get("cooling_fan_speed"))],
        ["Hilfslüfter", _fan_text(print_state.get("big_fan1_speed"))],
        ["Kammerlüfter", _fan_text(print_state.get("big_fan2_speed"))],
        ["Hotend-Lüfter", _fan_text(print_state.get("heatbreak_fan_speed"))],
    ]
    airduct = device.get("airduct") or {}
    if airduct:
        rows.append(["Luftführung, Betriebsart", airduct.get("modeCur", "–")])
        parts = [f'{part.get("id")}: {part.get("state")} %' for part in airduct.get("parts") or []]
        if parts:
            rows.append(["Luftführung, Klappen/Lüfter (Nr.: Stellung)", ", ".join(parts)])
    groups.append({"title": "Lüfter und Luftführung", "rows": rows})

    # ---- Filament
    ams = print_state.get("ams") or {}
    tables = []
    rows = [["Aktiver Slot", ams.get("tray_now", "–")]]
    slot_number = 0
    for unit in ams.get("ams") or []:
        for zone_index, zone in enumerate(unit.get("zone_info") or []):
            if "humidity_raw" in zone or "humidity" in zone:
                rows.append([f'Feuchte, Einheit {unit.get("id")} Zone {zone_index + 1}',
                             f'{zone.get("humidity_raw", "–")} % (Stufe {zone.get("humidity", "–")})'])
        table_rows = []
        for tray in unit.get("tray") or []:
            if not tray.get("tray_type"):
                continue
            slot_number += 1
            table_rows.append([slot_number, tray.get("tray_sub_brands") or tray.get("tray_type"), "#" + str(tray.get("tray_color", "888888"))[:6],
                          f'{tray["remain"]} %' if _i(tray.get("remain"), -1) >= 0 else "–",
                          f'{tray["remain_g"]} g' if _i(tray.get("remain_g"), -1) >= 0 else "–",
                          f'{tray.get("nozzle_temp_min", "–")}–{tray.get("nozzle_temp_max", "–")} °C',
                          f'{tray.get("drying_temp", "–")} °C / {tray.get("drying_time", "–")} h',
                          tray.get("tray_id_name") or "–",
                          "ja" if tray.get("tag_uid") and set(str(tray["tag_uid"])) != {"0"} else "nein"])
        if table_rows:
            tables.append({"title": f'Filamenteinheit {unit.get("id")}',
                           "head": ["Slot", "Material", "Farbe", "Rest", "Rest (Gewicht)", "Düsentemp.", "Trocknen", "Bambu-Kennung", "RFID"],
                           "rows": table_rows})
    groups.append({"title": "Filament", "rows": rows, "tables": tables})

    # ---- Duesen
    nozzles = device.get("nozzle") or {}
    # Nummer wie am Drucker: Platz im Magazin, 1 bis 9 ("addr_id" zählt ab 0). Die Kennung "id" taugt dafür nicht,
    # sie ist 16 + Platz und springt auf 0, sobald die Düse im Druckkopf sitzt.
    table_rows = [[(str(_i(nozzle.get("addr_id"), -1) + 1) if nozzle.get("addr_id") is not None else "–")
                   + (" (im Druckkopf)" if nozzle.get("id") == 0 else ""), nozzle.get("type") or "–", f'{nozzle.get("diameter", "–")} mm', nozzle.get("fila_id") or "–",
              "#" + str(nozzle.get("color_m", "888888"))[:6], _temp_txt(*_temp2(nozzle.get("temp"))), _nozzle_hours_text(nozzle.get("p_t")), nozzle.get("c_t", "–")]
             for nozzle in nozzles.get("info") or []]
    def nozzle_number_text(nozzle_id):
        return str(nozzle_id - 15) if isinstance(nozzle_id, int) and nozzle_id >= 16 else "–"
    rows = [["Aktive Düse", nozzle_number_text(nozzles.get("src_id"))], ["Ziel-Düse", nozzle_number_text(nozzles.get("tar_id"))],
            ["Werkzeughalter, Position", (device.get("holder") or {}).get("pos", "–")]]
    groups.append({"title": "Düsen und Werkzeuge", "rows": rows,
                   "tables": [{"title": "Düsen", "head": ["Düse", "Typ", "Durchmesser", "Filament", "Farbe", "Temperatur", "Druckzeit", "Wechsel"],
                               "rows": table_rows}] if table_rows else []})

    # ---- Kamera
    camera, monitoring = print_state.get("ipcam") or {}, print_state.get("xcam") or {}
    rows = [
        ["Auflösung", camera.get("resolution", "–")],
        ["Lokaler Kamerastream (LAN Only Liveview)", "an" if str(camera.get("rtsp_url", "")).startswith("rtsp") else "aus"],
        ["Aufzeichnung", _yes_no(camera.get("ipcam_record"))],
        ["Zeitraffer", _yes_no(camera.get("timelapse"))],
        ["Drucküberwachung", _yes_no(monitoring.get("printing_monitor"))],
        ["Spaghetti-Erkennung", _yes_no(monitoring.get("spaghetti_detector"))],
        ["Prüfung der ersten Schicht", _yes_no(monitoring.get("first_layer_inspector"))],
        ["Erkennung der Druckplatte", _yes_no(monitoring.get("buildplate_marker_detector"))],
        ["Druck bei Fehler anhalten", f'{_yes_no(monitoring.get("print_halt"))} (Empfindlichkeit: {monitoring.get("halt_print_sensitivity", "–")})'],
    ]
    groups.append({"title": "Kamera und Überwachung", "rows": rows})

    # ---- Speicher
    camera_storage = device.get("cam") or {}
    rows = []
    for storage in device.get("storage") or []:
        rows.append([f'Externer Speicher ({storage.get("name", "?")})', f'{_gigabytes(storage.get("used"))} belegt von {_gigabytes(storage.get("total"))}'])
    if "tl_internal_total_kb" in camera_storage:
        rows.append(["Interner Speicher für Zeitraffer", f'{_gigabytes(camera_storage.get("tl_internal_free_kb"))} frei von {_gigabytes(camera_storage.get("tl_internal_total_kb"))}'])
    rows.append(["Externer Speicher erkannt", _yes_no(print_state.get("sdcard"))])
    groups.append({"title": "Speicher", "rows": rows})

    # ---- Netzwerk und System
    rows = [["WLAN-Signal", print_state.get("wifi_signal", "–")]]
    for network in (print_state.get("net") or {}).get("info") or []:
        ip = _ip_text(network.get("ip"))
        if ip:
            rows.append(["IP-Adresse", ip + (f' (Antwortzeit {network.get("rtt")} ms)' if network.get("rtt") else "")])
    for light in print_state.get("lights_report") or []:
        rows.append([{"chamber_light": "Kammerlicht", "work_light": "Arbeitslicht"}.get(light.get("node"), f'Licht ({light.get("node")})'),
                     {"on": "an", "off": "aus", "flashing": "blinkt"}.get(light.get("mode"), light.get("mode"))])
    if (print_state.get("printer") or {}).get("print_time") is not None:
        rows.append(["Druckstunden gesamt (laut Drucker)", print_state["printer"]["print_time"]])
    upgrade = print_state.get("upgrade_state") or {}
    if upgrade:
        rows.append(["Firmware-Update verfügbar", "ja" if _i(upgrade.get("new_version_state")) == 1 else "nein"])
    module_rows = [[module.get("name", "–"), module.get("sw_ver", "–"), module.get("hw_ver", "–")] for module in (info or {}).get("module") or []]
    groups.append({"title": "Netzwerk und System", "rows": rows,
                   "tables": [{"title": "Firmware der Baugruppen", "head": ["Baugruppe", "Software", "Hardware"], "rows": module_rows}] if module_rows else []})

    # ---- Meldungen
    hms = print_state.get("hms") or []
    rows = [["Aktive Störungsmeldungen", len(hms)],
            ["Fehlercode Druck", print_state.get("print_error", 0)],
            ["Fehlercode Steuerung", print_state.get("mc_print_error_code", print_state.get("mc_err", 0))],
            ["Abbruchgrund", print_state.get("fail_reason", 0)]]
    groups.append({"title": "Störungen" + (f" ({len(hms)})" if hms else ""), "rows": rows,
                   "tables": [{"title": "Meldungen", "head": ["Bereich (attr)", "Code"],
                               "rows": [[message.get("attr", "–"), message.get("code", "–")] for message in hms]}] if hms else []})
    return groups
