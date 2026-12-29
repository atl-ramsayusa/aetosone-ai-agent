"""Fast local decisions. Pure functions: no network, so routine control works without internet."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta

from .model import DEAD, Device, Room

FAN_STOP = 1.5  # degrees under the starting point, so a fan does not start and stop around one value


@dataclass
class Settings:
    """What applies in one room. The dashboard's settings fill this in."""

    comfort_temp: float = 26
    fan_start: float = 1
    fan_full: float = 6
    ac_start: float = 2
    heat_below: float = 18
    vacancy_minutes: int = 30
    dark_lux: int = 40
    day_level: int = 100
    evening_level: int = 80
    night_level: int = 15
    day_kelvin: int = 4200
    evening_kelvin: int = 2900
    sleep_start: str = "23:00"
    sleep_end: str = "06:00"
    sleep_lights: bool = True


@dataclass
class Reading:
    temperature: float | None
    humidity: float | None
    lux: float | None
    occupied: bool | None  # None: no working sensor, so neither switch on nor off
    dark: bool | None
    asleep: bool


@dataclass
class Action:
    entity_id: str
    service: str
    data: dict
    reason: str


def _number(states: dict, entity_id: str) -> float | None:
    state = states.get(entity_id)
    if not state or state["state"] in DEAD:
        return None
    try:
        value = float(state["state"])
    except ValueError:
        return None
    if state["attributes"].get("unit_of_measurement") == "°F":
        value = (value - 32) * 5 / 9
    return value


def _mean(states: dict, ids: list[str], low: float, high: float) -> float | None:
    values = [v for v in (_number(states, i) for i in ids) if v is not None and low <= v <= high]
    return sum(values) / len(values) if values else None


def _clock(text: str) -> time:
    return time.fromisoformat(text)


def is_asleep(now: datetime, settings: Settings) -> bool:
    start, end, at = _clock(settings.sleep_start), _clock(settings.sleep_end), now.time()
    return start <= at < end if start <= end else at >= start or at < end


def read_room(room: Room, states: dict, now: datetime, settings: Settings, seen: dict[str, datetime],
              started: datetime) -> Reading:
    """`seen` is when each presence sensor last reported someone, `started` when we began listening."""
    vacancy = timedelta(minutes=settings.vacancy_minutes)
    answers: list[bool | None] = []
    for entity_id in room.presence:
        state = states.get(entity_id)
        if not state or state["state"] in DEAD:
            continue
        if state["state"] == "on" or (entity_id in seen and now - seen[entity_id] < vacancy):
            answers.append(True)
        else:
            # A room is only empty once we have watched it long enough ourselves: after a restart
            # Home Assistant's own times start again and say nothing about people.
            answers.append(False if now - started >= vacancy else None)
    occupied = True if True in answers else None if None in answers or not answers else False
    lux = _mean(states, room.lux, 0, 200000)
    sun = states.get("sun.sun")
    dark = None
    if lux is not None:
        dark = lux < settings.dark_lux
    elif sun and sun["state"] not in DEAD:
        dark = float(sun["attributes"].get("elevation", 90)) < 3
    return Reading(_mean(states, room.temperature, -20, 60), _mean(states, room.humidity, 0, 100), lux,
                   occupied, dark, is_asleep(now, settings))


def _within(device: Device, value: float) -> float:
    """Keep to the limits the person set for this device."""
    if device.high is not None:
        value = min(value, device.high)
    return value if device.low is None else max(value, device.low)


def _fan(device: Device, state: dict, reading: Reading, settings: Settings, comfort: float) -> Action | None:
    on = state["state"] == "on"
    if reading.occupied is False:
        return Action(device.entity_id, "fan.turn_off", {}, "the room is empty") if on else None
    if not reading.occupied or reading.temperature is None:
        return None
    # Humid air feels warmer. Limited to 2 degrees either way.
    feels = reading.temperature + max(-2, min(2, ((reading.humidity or 50) - 50) * 0.05))
    text = f"it feels like {feels:.1f} °C"
    start = comfort + settings.fan_start
    if on and feels < start - FAN_STOP:
        return Action(device.entity_id, "fan.turn_off", {}, text)
    if feels < start and not on:
        return None
    if not state["attributes"].get("supported_features", 0) & 1:
        return None if on else Action(device.entity_id, "fan.turn_on", {}, text)
    step = float(state["attributes"].get("percentage_step") or 1)
    share = max(0.0, min(1.0, (feels - start) / max(1, settings.fan_full - settings.fan_start)))
    wanted = _within(device, 20 + share * 80)
    wanted = min(device.high or 100, round(max(step, round(wanted / step) * step)))
    current = float(state["attributes"].get("percentage") or 0) if on else 0
    # Smaller differences are rounding by the fan, not a real change.
    if on and abs(current - wanted) < max(step * 0.75, 12):
        return None
    return Action(device.entity_id, "fan.turn_on", {"percentage": wanted}, text)


def _climate(device: Device, state: dict, reading: Reading, settings: Settings, comfort: float) -> Action | None:
    mode = state["state"]
    attributes = state["attributes"]
    if reading.occupied is False:
        return Action(device.entity_id, "climate.set_hvac_mode", {"hvac_mode": "off"},
                      "the room is empty") if mode != "off" else None
    if not reading.occupied or reading.temperature is None:
        return None
    modes = attributes.get("hvac_modes") or []
    if mode == "off":
        if reading.temperature >= comfort + settings.ac_start and "cool" in modes:
            wanted_mode = "cool"
        elif reading.temperature < settings.heat_below and "heat" in modes:
            wanted_mode = "heat"
        else:
            return None
    elif mode in ("cool", "heat"):
        wanted_mode = mode
    else:
        return None  # dry, fan-only and auto were chosen by a person
    target = comfort if wanted_mode == "cool" else settings.heat_below + 3
    if reading.asleep and wanted_mode == "cool":
        target += 1
    target = _within(device, target)
    target = round(max(attributes.get("min_temp", 16), min(attributes.get("max_temp", 30), target)))
    current = attributes.get("temperature")
    if mode == wanted_mode and current is not None and abs(float(current) - target) < 1:
        return None
    return Action(device.entity_id, "climate.set_temperature", {"temperature": target, "hvac_mode": wanted_mode},
                  f"the room is {reading.temperature:.1f} °C")


def light_look(kind: str, reading: Reading, now: datetime, settings: Settings, goal: dict) -> tuple[int, int]:
    """Brightness percent and colour temperature: cooler by day, warm in the evening, dim at night."""
    if reading.asleep:
        level = goal.get("fixed_level", settings.night_level)
        return (min(5, level), 2200) if kind == "ambient" else (level, 2200)
    evening = now.hour >= 18 or now.hour < 5
    level, kelvin = (settings.evening_level, settings.evening_kelvin) if evening else (settings.day_level, settings.day_kelvin)
    level = goal.get("fixed_level", goal.get("light_level", level))
    kelvin = goal.get("light_kelvin", kelvin)
    return (max(5, round(level * 0.4)), min(kelvin, 2700)) if kind == "ambient" else (level, kelvin)


def _light(device: Device, state: dict, reading: Reading, now: datetime, settings: Settings,
           goal: dict) -> Action | None:
    on = state["state"] == "on"
    if reading.occupied is False:
        return Action(device.entity_id, f"{device.domain}.turn_off", {}, "the room is empty") if on else None
    if not reading.occupied:
        return None
    if not on:
        if not reading.dark:
            return None
        if reading.asleep and (device.kind == "ambient" or not settings.sleep_lights):
            return None
        if device.kind == "ambient" and goal.get("ambient") is False:
            return None
    if device.domain != "light":
        return None if on else Action(device.entity_id, f"{device.domain}.turn_on", {}, "someone is there and it is dark")
    level, kelvin = light_look(device.kind, reading, now, settings, goal)
    level = round(_within(device, level))
    attributes = state["attributes"]
    modes = set(attributes.get("supported_color_modes") or [])
    data: dict = {}
    if modes - {"onoff", "unknown"}:
        current = (attributes.get("brightness") or 0) / 255 * 100
        if not on or abs(current - level) >= 15:
            data["brightness_pct"] = level
    if "color_temp" in modes:
        kelvin = max(attributes.get("min_color_temp_kelvin") or 2000, min(attributes.get("max_color_temp_kelvin") or 6500, kelvin))
        if not on or abs((attributes.get("color_temp_kelvin") or kelvin) - kelvin) >= 400:
            data["color_temp_kelvin"] = kelvin
    if on and not data:
        return None
    reason = "matching the light to the time of day" if on else "someone is there and it is dark"
    return Action(device.entity_id, "light.turn_on", data, reason)


def decide(room: Room, states: dict, now: datetime, settings: Settings, reading: Reading,
           goal: dict | None = None) -> list[Action]:
    """`goal` holds the AI's wishes and, above those, what the room's schedule asks for."""
    goal = goal or {}
    comfort = goal.get("comfort_temp", settings.comfort_temp)
    actions = []
    for device in room.devices:
        state = states.get(device.entity_id)
        if not state or state["state"] in DEAD:
            continue
        if device.kind == "fan":
            action = _fan(device, state, reading, settings, comfort)
        elif device.kind == "climate":
            action = _climate(device, state, reading, settings, comfort)
        elif device.kind in ("light", "ambient"):
            action = _light(device, state, reading, now, settings, goal)
        else:
            action = None
        if action:
            actions.append(action)
    return actions
