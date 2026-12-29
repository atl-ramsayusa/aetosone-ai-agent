"""Everything the person can change on the dashboard, checked and kept in the app's private folder."""

from __future__ import annotations

import json
from datetime import datetime, time
from pathlib import Path

# key: (default, lowest, highest, step, unit, label, group). Whole numbers when the step is whole.
NUMBERS = {
    "comfort_temp": (26, 20, 30, 0.5, "°C", "Comfort temperature", "Temperature"),
    "fan_start": (1, 0, 5, 0.5, "°C above comfort", "Fans start at", "Temperature"),
    "fan_full": (6, 2, 12, 0.5, "°C above comfort", "Fans reach full speed at", "Temperature"),
    "ac_start": (2, 0.5, 6, 0.5, "°C above comfort", "AC starts at", "Temperature"),
    "heat_below": (18, 5, 22, 0.5, "°C", "Heating starts below", "Temperature"),
    "vacancy_minutes": (30, 2, 240, 1, "minutes", "Room counts as empty after", "Presence"),
    "dark_lux": (40, 1, 1000, 1, "lux", "Room counts as dark below", "Lights"),
    "day_level": (100, 5, 100, 1, "%", "Brightness by day", "Lights"),
    "evening_level": (80, 5, 100, 1, "%", "Brightness in the evening", "Lights"),
    "night_level": (15, 1, 100, 1, "%", "Brightness in sleep time", "Lights"),
    "day_kelvin": (4200, 2200, 6500, 100, "K", "Light colour by day", "Lights"),
    "evening_kelvin": (2900, 2200, 6500, 100, "K", "Light colour in the evening", "Lights"),
    "manual_hold_minutes": (60, 5, 1440, 1, "minutes", "Leave a device alone after a change by hand", "Limits"),
    "max_per_hour": (12, 1, 30, 1, "times", "Most changes to one device in an hour", "Limits"),
    "ai_interval_minutes": (30, 10, 1440, 1, "minutes", "Time between AI reviews", "AI review"),
}
ONLY_GENERAL = {"manual_hold_minutes", "max_per_hour", "ai_interval_minutes"}
TIMES = {"sleep_start": ("23:00", "Sleep time starts"), "sleep_end": ("06:00", "Sleep time ends")}
CONTROL = ("auto", "off_only", "never")
MAX_PERIODS = 20
PERIOD = {"comfort_temp": (20, 30), "light_level": (1, 100)}


class SettingsError(ValueError):
    """A fault written for the person reading the dashboard."""


def _number(value, low: float, high: float, label: str, whole: bool = False):
    try:
        value = float(value)
    except (TypeError, ValueError) as err:
        raise SettingsError(f"{label}: enter a number") from err
    if not low <= value <= high:
        raise SettingsError(f"{label}: enter a number from {low} to {high}")
    return round(value) if whole or value == int(value) else value


def _clock(value, label: str) -> str:
    try:
        return time.fromisoformat(str(value)).strftime("%H:%M")
    except ValueError as err:
        raise SettingsError(f"{label}: enter a time such as 22:30") from err


def _values(data: dict, general: bool) -> dict:
    """Empty fields are left out: they follow the general rules, or the built-in value."""
    out = {}
    for key, (_, low, high, step, _, label, _) in NUMBERS.items():
        if data.get(key) not in (None, "") and (general or key not in ONLY_GENERAL):
            out[key] = _number(data[key], low, high, label, step == int(step))
    for key, (_, label) in TIMES.items():
        if data.get(key):
            out[key] = _clock(data[key], label)
    return out


def _period(data: dict) -> dict:
    start, end = _clock(data.get("start"), "Schedule start"), _clock(data.get("end"), "Schedule end")
    if start == end:
        raise SettingsError("Schedule: the start and end must differ")
    days = sorted({d for d in data.get("days") or [] if d in range(7)})
    if not days:
        raise SettingsError("Schedule: choose at least one day")
    out = {"days": days, "start": start, "end": end, "pause": data.get("pause") is True}
    if not out["pause"]:
        for key, (low, high) in PERIOD.items():
            if data.get(key) not in (None, ""):
                out[key] = _number(data[key], low, high, "Schedule", key == "light_level")
        if not PERIOD.keys() & out.keys():
            raise SettingsError("Schedule: set a temperature or brightness, or pause automatic control")
    return out


def active_period(periods: list[dict], now: datetime) -> dict | None:
    """The first period that covers this moment. One that runs past midnight belongs to the day it starts."""
    at, today = now.strftime("%H:%M"), now.weekday()
    for period in periods:
        start, end, days = period["start"], period["end"], period["days"]
        if start < end:
            inside = start <= at < end and today in days
        else:
            inside = (at >= start and today in days) or (at < end and (today - 1) % 7 in days)
        if inside:
            return period
    return None


class Store:
    def __init__(self, file: Path) -> None:
        self.file = file
        self.general: dict = {}
        self.rooms: dict[str, dict] = {}
        self.devices: dict[str, dict] = {}
        try:
            saved = json.loads(file.read_text())
        except FileNotFoundError:
            return
        self.general, self.rooms, self.devices = saved["general"], saved["rooms"], saved["devices"]

    def _save(self) -> None:
        temp = self.file.with_suffix(".tmp")
        temp.write_text(json.dumps({"general": self.general, "rooms": self.rooms, "devices": self.devices}))
        temp.replace(self.file)

    def set_general(self, data: dict) -> None:
        self.general = _values(data, True) | {
            "use_home_assistant_ai": data.get("use_home_assistant_ai") is not False,
            "pause_fans_entity": str(data.get("pause_fans_entity") or "")}
        self._save()

    def set_room(self, area: str, data: dict) -> None:
        periods = data.get("periods") or []
        if len(periods) > MAX_PERIODS:
            raise SettingsError(f"Schedule: at most {MAX_PERIODS} periods for one room")
        room = _values(data, False) | {k: data[k] for k in ("enabled", "ai", "sleep_lights") if isinstance(data.get(k), bool)}
        self.rooms[area] = room | {"periods": [_period(p) for p in periods]}
        self._save()

    def set_device(self, entity_id: str, data: dict) -> None:
        out = {}
        if data.get("control") in CONTROL[1:]:
            out["control"] = data["control"]
        if data.get("kind") in ("light", "ambient") and entity_id.startswith(("light.", "switch.")):
            out["kind"] = data["kind"]
        if data.get("include") is True:
            out["include"] = True
        limits = (10, 35) if entity_id.startswith("climate.") else (1, 100)
        for key, label in (("low", "Lowest"), ("high", "Highest")):
            if data.get(key) not in (None, ""):
                out[key] = _number(data[key], *limits, label)
        if out.get("low", 0) > out.get("high", 100):
            raise SettingsError("The lowest value must not be above the highest")
        self.devices.pop(entity_id, None)
        if out:
            self.devices[entity_id] = out
        self._save()

    # Reading

    def value(self, key: str):
        """A general rule, or its built-in value."""
        if key in self.general:
            return self.general[key]
        if key in NUMBERS:
            return NUMBERS[key][0]
        if key in TIMES:
            return TIMES[key][0]
        return {"use_home_assistant_ai": True, "pause_fans_entity": "input_boolean.pause_automatic_fans"}[key]

    def all_general(self) -> dict:
        return {k: self.value(k) for k in (*NUMBERS, *TIMES, "use_home_assistant_ai", "pause_fans_entity")}

    def room(self, area: str, name: str) -> dict:
        """What applies in one room: its own settings over the general ones."""
        return self.all_general() | {"enabled": True, "ai": True, "sleep_lights": "bedroom" not in name.lower(),
                                     "periods": []} | self.rooms.get(area, {})


def fields() -> list[dict]:
    """Describes the settings, so the dashboard can build its forms."""
    return ([{"key": k, "type": "number", "default": d, "min": low, "max": high, "step": step, "unit": unit, "label": label,
              "group": group, "room": k not in ONLY_GENERAL} for k, (d, low, high, step, unit, label, group) in NUMBERS.items()]
            + [{"key": k, "type": "time", "default": d, "label": label, "group": "Sleep time", "room": True}
               for k, (d, label) in TIMES.items()])
