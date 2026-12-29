"""What the home contains: rooms, devices, sensors and who already controls them."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Entities from these platforms have no hardware of their own behind them.
VIRTUAL_PLATFORMS = {"template", "generic_thermostat", "demo", "group", "switch_as_x", "kitchen_sink", "mqtt_statestream"}
OPT_IN_LABEL = "aetosone_ai"
AMBIENT_LABEL = "ambient"
ROUTINE = {"light", "fan", "climate"}
# Controlled only when the person puts the opt-in label on them.
OPT_IN = {"switch", "cover", "media_player", "humidifier", "vacuum", "water_heater", "input_boolean", "scene"}
DEAD = {"unavailable", "unknown", None}

_LIGHT_NAME = re.compile(r"\b(light|lamp|bulb|tube ?light)\b", re.I)
_NOT_ROOM_LIGHT = re.compile(r"planter|grow|indicator|\bled\b.*esp|camera", re.I)
_AMBIENT_NAME = re.compile(r"ambient|ambience|mood|strip|backlight|cove", re.I)
_UNSAFE_COVER = {"garage", "gate", "door"}
_ENTITY_ID = re.compile(r"\b[a-z_]+\.[a-z0-9_]+\b")


@dataclass
class Device:
    entity_id: str
    name: str
    kind: str  # light, ambient, fan, climate or other
    area: str | None = None
    owners: list[str] = field(default_factory=list)
    control: str = "auto"  # or off_only, never: the person's choice
    low: float | None = None  # limits for speed, brightness or temperature
    high: float | None = None

    @property
    def domain(self) -> str:
        return self.entity_id.split(".", 1)[0]


@dataclass
class Room:
    area: str
    name: str
    temperature: list[str] = field(default_factory=list)
    humidity: list[str] = field(default_factory=list)
    lux: list[str] = field(default_factory=list)
    presence: list[str] = field(default_factory=list)
    unused: list[str] = field(default_factory=list)  # sensors the person switched off here
    devices: list[Device] = field(default_factory=list)


@dataclass
class Home:
    rooms: dict[str, Room] = field(default_factory=dict)
    unplaced: list[Device] = field(default_factory=list)
    unplaced_sensors: list[str] = field(default_factory=list)
    others: list[Device] = field(default_factory=list)  # can be handed to the agent, but are not
    virtual: list[str] = field(default_factory=list)
    weather: str | None = None

    def devices(self) -> list[Device]:
        return [d for r in self.rooms.values() for d in r.devices] + self.unplaced

    def find(self, entity_id: str) -> Device | None:
        return next((d for d in self.devices() + self.others if d.entity_id == entity_id), None)

    def sensors(self) -> set[str]:
        return {s for r in self.rooms.values() for s in r.presence + r.temperature + r.humidity + r.lux + r.unused
                } | set(self.unplaced_sensors)


def _name(state: dict) -> str:
    return str(state.get("attributes", {}).get("friendly_name") or state["entity_id"])


def _kind(entity_id: str, state: dict, labels: set[str]) -> str | None:
    """The kind of device, "candidate" for one the person may hand over, or None for one never touched."""
    domain = entity_id.split(".", 1)[0]
    name = _name(state)
    if domain == "light" or (domain == "switch" and _LIGHT_NAME.search(name)):
        if _NOT_ROOM_LIGHT.search(name) and OPT_IN_LABEL not in labels:
            return None
        return "ambient" if AMBIENT_LABEL in labels or _AMBIENT_NAME.search(name) else "light"
    if domain in ("fan", "climate"):
        return domain
    if domain not in OPT_IN or (domain == "cover" and state["attributes"].get("device_class") in _UNSAFE_COVER):
        return None
    return "other" if OPT_IN_LABEL in labels else "candidate"


def discover(states: dict[str, dict], entities: list[dict], devices: list[dict],
             areas: list[dict], choices: dict[str, dict] | None = None) -> Home:
    """Build the home from Home Assistant's registries, so new devices appear by themselves.

    `choices` are the person's settings for single devices and sensors.
    """
    registry = {e["entity_id"]: e for e in entities}
    device_by_id = {d["id"]: d for d in devices}
    home = Home(rooms={a["area_id"]: Room(a["area_id"], a["name"]) for a in areas})
    for entity_id, state in sorted(states.items()):
        domain = entity_id.split(".", 1)[0]
        entry = registry.get(entity_id, {})
        device = device_by_id.get(entry.get("device_id"), {})
        labels = set(entry.get("labels") or []) | set(device.get("labels") or [])
        choice = (choices or {}).get(entity_id, {})
        if choice.get("include"):
            labels.add(OPT_IN_LABEL)
        real = bool(entry) and entry.get("platform") not in VIRTUAL_PLATFORMS
        if not real and OPT_IN_LABEL not in labels:
            if domain in ROUTINE:
                home.virtual.append(entity_id)
            continue
        if entry.get("entity_category") or entry.get("hidden_by"):
            continue
        if domain == "weather":
            home.weather = home.weather or entity_id
        room = home.rooms.get(entry.get("area_id") or device.get("area_id"))
        device_class = state["attributes"].get("device_class")
        slot = None
        if domain == "sensor":
            slot = {"temperature": "temperature", "humidity": "humidity", "illuminance": "lux"}.get(device_class)
        elif domain == "binary_sensor" and device_class in ("motion", "occupancy", "presence"):
            slot = "presence"
        if slot:
            if room and choice.get("control") == "never":
                room.unused.append(entity_id)
            elif room:
                getattr(room, slot).append(entity_id)
            else:
                home.unplaced_sensors.append(entity_id)
            continue
        kind = _kind(entity_id, state, labels)
        if kind:
            if kind in ("light", "ambient"):
                kind = choice.get("kind", kind)
            found = Device(entity_id, _name(state), "other" if kind == "candidate" else kind, room.area if room else None,
                           control=choice.get("control", "auto"), low=choice.get("low"), high=choice.get("high"))
            (home.others if kind == "candidate" else room.devices if room else home.unplaced).append(found)
    return home


def _collect(node, out: dict[str, set[str]]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("area_id", "device_id", "label_id", "floor_id"):
                out[key].update([value] if isinstance(value, str) else [v for v in value or [] if isinstance(v, str)])
            else:
                _collect(value, out)
    elif isinstance(node, list):
        for value in node:
            _collect(value, out)
    elif isinstance(node, str):
        out["entity_id"].update(_ENTITY_ID.findall(node))


def controlled_by(config: dict, scripts: dict[str, dict], states: dict[str, dict], entities: list[dict],
                  devices: list[dict], areas: list[dict]) -> set[str]:
    """Entities an automation can act on. Triggers and conditions only read, so they don't count.

    A blueprint automation has only its inputs, so every input counts as controlled.
    """
    out: dict[str, set[str]] = {k: set() for k in ("entity_id", "area_id", "device_id", "label_id", "floor_id")}
    if "use_blueprint" in config:
        _collect(config["use_blueprint"].get("input") or {}, out)
    _collect(config.get("actions", config.get("action")) or [], out)
    todo, seen = set(out["entity_id"]), set()
    while todo:
        entity_id = todo.pop()
        if entity_id in seen:
            continue
        seen.add(entity_id)
        if entity_id in scripts:
            _collect(scripts[entity_id], out)
        # Groups and scenes list their members in this attribute.
        members = states.get(entity_id, {}).get("attributes", {}).get("entity_id")
        if isinstance(members, (list, tuple)):
            out["entity_id"].update(members)
        todo |= out["entity_id"] - seen
    out["area_id"] |= {a["area_id"] for a in areas
                       if a.get("floor_id") in out["floor_id"] or out["label_id"] & set(a.get("labels") or [])}
    device_by_id = {d["id"]: d for d in devices}
    result = {e for e in out["entity_id"] if e in states}
    for entry in entities:
        device = device_by_id.get(entry.get("device_id"), {})
        if (entry.get("device_id") in out["device_id"]
                or (entry.get("area_id") or device.get("area_id")) in out["area_id"]
                or out["label_id"] & (set(entry.get("labels") or []) | set(device.get("labels") or []))):
            result.add(entry["entity_id"])
    return result
