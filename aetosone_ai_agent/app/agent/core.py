"""The agent: keeps the live picture of the home, decides, checks the limits and acts."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .ai import Planner
from .ha import HomeAssistant
from .model import DEAD, Home, Room, controlled_by, discover
from .providers import Providers
from .rules import Action, Reading, Settings, decide, read_room
from .settings import SettingsError, Store, active_period

log = logging.getLogger("agent")

TICK = 60
REDISCOVER = 600
PLAN_LIFE = 3 * 3600
SETTLE = 30            # seconds in which a device may still be reporting our own command
MIN_GAP = 60           # seconds between two commands to one device
LOG_SIZE = 1000
WATCHED = ("percentage", "brightness", "color_temp_kelvin", "temperature", "preset_mode")
# What a person can do with a device on the dashboard: action -> (domains, service, field, lowest, highest)
COMMANDS = {
    "speed": ("fan", "set_percentage", "percentage", 0, 100),
    "brightness": ("light", "turn_on", "brightness_pct", 1, 100),
    "colour": ("light", "turn_on", "color_temp_kelvin", 2000, 6500),
    "temperature": ("climate", "set_temperature", "temperature", 10, 35),
    "position": ("cover", "set_cover_position", "position", 0, 100),
    "volume": ("media_player", "volume_set", "volume_level", 0, 1),
}
SWITCHED = {"light", "fan", "switch", "input_boolean", "humidifier", "media_player", "water_heater"}


class Agent:
    def __init__(self, data_dir: Path) -> None:
        self.store = Store(data_dir / "settings.json")
        self.file = data_dir / "state.json"
        self.services = Providers(data_dir / "providers.json")
        self.states: dict[str, dict] = {}
        self.home = Home()
        self.ha: HomeAssistant | None = None
        self.planner: Planner | None = None
        self.connected = False
        self.ownership_known = False
        self.zone = ZoneInfo("UTC")
        self.hold: dict[str, float] = {}
        self.sent: dict[str, deque] = {}
        self.last: dict[str, Action] = {}
        self.seen: dict[str, datetime] = {}
        self.started = datetime.now(ZoneInfo("UTC"))
        self.commanded: dict[str, float] = {}
        self.contexts: deque[str] = deque(maxlen=500)
        self.log: deque[dict] = deque(maxlen=LOG_SIZE)
        self.plan: dict = {}
        self.plan_at = 0.0
        self.plan_try = 0.0
        self.plan_by = ""
        self.ai_errors: list[str] = []
        self.mode = "watch"
        self._wake = asyncio.Event()
        self._saved = ""
        self._load()

    def _load(self) -> None:
        try:
            saved = json.loads(self.file.read_text())
        except (OSError, ValueError):
            return
        self.mode = "act" if saved.get("mode") == "act" else "watch"
        for entry in saved.get("log", []):
            entry.setdefault("kind", "done" if entry["done"] else "would" if entry["what"].startswith("Would") else "failed")
            self.log.append(entry)
        now = time.time()
        self.hold = {k: v for k, v in saved.get("hold", {}).items() if v > now}

    def save(self) -> None:
        text = json.dumps({"mode": self.mode, "log": list(self.log), "hold": self.hold})
        if text == self._saved:
            return  # spares the storage card: this runs every minute
        temp = self.file.with_suffix(".tmp")
        temp.write_text(text)
        temp.replace(self.file)
        self._saved = text

    def set_mode(self, mode: str) -> None:
        if mode not in ("watch", "act"):
            raise ValueError("mode must be watch or act")
        self.mode = mode
        self.note("Agent", "Now controlling devices" if mode == "act" else "Now only watching", "changed on the dashboard", "person")
        self.save()
        self._wake.set()

    def note(self, who: str, what: str, why: str, kind: str = "done", room: str | None = None) -> None:
        """`kind` is done, would, failed, person or ai."""
        # In watch mode the same suggestion comes up every minute; keep only its first time.
        for old in reversed(self.log):
            if old["who"] == who:
                if (old["what"], old["kind"]) == (what, kind) and kind != "person":
                    return
                break
        self.log.append({"at": datetime.now(self.zone).isoformat(timespec="seconds"),
                         "who": who, "what": what, "why": why, "kind": kind, "room": room, "done": kind != "failed" and kind != "would"})
        log.info("%s: %s (%s) [%s]", who, what, why, kind)

    # Live state

    def on_event(self, event: dict) -> None:
        if event.get("event_type") in ("entity_registry_updated", "device_registry_updated", "area_registry_updated",
                                       "automation_reloaded"):
            self._stale = True
            return
        data = event.get("data", {})
        entity_id, new, old = data.get("entity_id"), data.get("new_state"), data.get("old_state")
        if not entity_id:
            return
        if new is None:
            self.states.pop(entity_id, None)
            return
        self.states[entity_id] = new
        if entity_id.startswith("automation.") and (old or {}).get("state") != new["state"]:
            # Someone may have switched an automation on: don't act again before ownership is re-read.
            self._stale, self.ownership_known = True, False
        if entity_id in self._presence and "on" in (new["state"], (old or {}).get("state")):
            self.seen[entity_id] = datetime.now(ZoneInfo("UTC"))
        if old and entity_id in self._controllable:
            self._check_manual(entity_id, old, new)
        if entity_id in self._sensors and (old or {}).get("state") != new["state"]:
            self._wake.set()

    _stale = False
    _controllable: frozenset = frozenset()
    _sensors: frozenset = frozenset()
    _presence: frozenset = frozenset()

    def _check_manual(self, entity_id: str, old: dict, new: dict) -> None:
        if old["state"] in DEAD or new["state"] in DEAD:
            return
        if time.time() - self.commanded.get(entity_id, 0) < SETTLE:
            return  # already handled when the person used the dashboard
        changed = old["state"] != new["state"] or any(
            old["attributes"].get(k) != new["attributes"].get(k) for k in WATCHED)
        context = new.get("context") or {}
        ours = context.get("id") in self.contexts or context.get("parent_id") in self.contexts
        # Cloud devices report back without our context, so also accept a change that matches our last
        # command for a short time. Off straight after our "on" is a person who disagrees.
        recent, last = self.sent.get(entity_id), self.last.get(entity_id)
        if recent and last and time.time() - recent[-1] < SETTLE:
            wanted_on = not (last.service.endswith("turn_off") or last.data.get("hvac_mode") == "off")
            ours = ours or (new["state"] != "off") == wanted_on
        if changed and not ours:
            fresh = self.hold.get(entity_id, 0) < time.time()
            self._person_changed(entity_id)
            device = self.home.find(entity_id)
            if fresh and device and not device.owners:
                self.note(device.name, f"Changed outside the agent, now {new['state']}",
                          "the agent leaves it alone for a while", "person", self._room_name(device))

    def _person_changed(self, entity_id: str) -> None:
        self.last.pop(entity_id, None)  # so our own next command is not taken for a repeat
        self.hold[entity_id] = max(self.hold.get(entity_id, 0), time.time() + self.store.value("manual_hold_minutes") * 60)

    def _room_name(self, device) -> str | None:
        room = self.home.rooms.get(device.area or "")
        return room.name if room else None

    # What a person does on the dashboard

    async def command(self, entity_id: str, do: str, value=None) -> None:
        """Works in watch mode and for devices that automations control: here a person decides."""
        device, state = self.home.find(entity_id), self.states.get(entity_id)
        if device is None or not state:
            raise SettingsError("This device can't be controlled here")
        if state["state"] in DEAD and device.domain != "scene":
            raise SettingsError(f"{device.name} is offline")
        domain, data = device.domain, {}
        if do in COMMANDS and COMMANDS[do][0] == domain:
            _, service, key, low, high = COMMANDS[do]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                raise SettingsError(f"Choose a value from {low} to {high}")
            data, text = {key: value}, f"Set {do} to {value}"
        elif do == "mode" and domain == "climate" and value in (state["attributes"].get("hvac_modes") or []):
            service, data, text = "set_hvac_mode", {"hvac_mode": value}, f"Set to {value}"
        elif do in ("on", "off") and domain in SWITCHED:
            service, text = f"turn_{do}", f"Turned {do}"
        elif do in ("open", "close") and domain == "cover":
            service, text = f"{do}_cover", "Opened" if do == "open" else "Closed"
        elif do == "on" and domain == "scene":
            service, text = "turn_on", "Activated"
        elif do in ("start", "return") and domain == "vacuum":
            service, text = ("start", "Started") if do == "start" else ("return_to_base", "Sent to its base")
        else:
            raise SettingsError("This device can't do that")
        self.commanded[entity_id] = time.time()
        await self.ha.call(domain, service, data, entity_id)
        self._person_changed(entity_id)
        self.note(device.name, text, "by you on the dashboard", "person", self._room_name(device))
        self.save()

    def leave_alone(self, entity_id: str, minutes) -> None:
        device = self.home.find(entity_id)
        if device is None or isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or not 0 <= minutes <= 7 * 1440:
            raise SettingsError("Choose a time of up to 7 days")
        self.last.pop(entity_id, None)
        if minutes:
            self.hold[entity_id] = time.time() + minutes * 60
        else:
            self.hold.pop(entity_id, None)
        self.note(device.name, f"Leave alone for {minutes} minutes" if minutes else "Automatic control resumed",
                  "by you on the dashboard", "person", self._room_name(device))
        self.save()
        self._wake.set()

    async def place(self, entity_id: str, area: str) -> None:
        """Set the room in Home Assistant itself, so everything else there knows it too."""
        if (area and area not in self.home.rooms) or not (self.home.find(entity_id) or entity_id in self.home.sensors()):
            raise SettingsError("That device or room is no longer there")
        await self.ha.send("config/entity_registry/update", entity_id=entity_id, area_id=area or None)
        await self.refresh()
        self._wake.set()

    async def change_settings(self, scope: str, id_: str, data: dict) -> None:
        if scope == "general":
            self.store.set_general(data)
        elif scope == "room":
            if id_ not in self.home.rooms:
                raise SettingsError("That room is no longer there")
            self.store.set_room(id_, data)
        else:
            if not (self.home.find(id_) or id_ in self.home.sensors()):
                raise SettingsError("That device is no longer there")
            self.store.set_device(id_, data)
            await self.refresh()
        self._wake.set()

    def settings_view(self) -> dict:
        return {"general": self.store.all_general(), "rooms": self.store.rooms, "devices": self.store.devices,
                "effective": {r.area: self.store.room(r.area, r.name) for r in self.home.rooms.values()},
                "helpers": sorted(s for s in self.states if s.startswith("input_boolean."))}

    async def refresh(self) -> None:
        self._stale = False
        ha = self.ha
        entities, devices, areas = await asyncio.gather(
            ha.send("config/entity_registry/list"), ha.send("config/device_registry/list"),
            ha.send("config/area_registry/list"))
        home = discover(self.states, entities, devices, areas, self.store.devices)
        scripts, automations, complete = {}, {}, True
        for entity_id, state in list(self.states.items()):
            domain = entity_id.split(".")[0]
            if domain == "script" or (domain == "automation" and state["state"] == "on"):
                try:
                    config = (await ha.send(f"{domain}/config", entity_id=entity_id))["config"] or {}
                except Exception as err:
                    log.warning("Could not read %s: %s", entity_id, err)
                    complete = complete and domain == "script"
                    continue
                (scripts if domain == "script" else automations)[entity_id] = config
        by_id = {d.entity_id: d for d in home.devices()}
        for automation, config in automations.items():
            name = self.states.get(automation, {}).get("attributes", {}).get("friendly_name", automation)
            for entity_id in controlled_by(config, scripts, self.states, entities, devices, areas) & by_id.keys():
                by_id[entity_id].owners.append(name)
        self.home = home
        self._controllable = frozenset(by_id)
        self._presence = frozenset(s for r in home.rooms.values() for s in r.presence)
        self._sensors = frozenset(s for r in home.rooms.values() for s in r.presence + r.temperature + r.lux)
        # If the picture changed while we were reading, the next round reads it again.
        self.ownership_known = complete and not self._stale

    # Acting

    def blocked(self, entity_id: str) -> str | None:
        """Why the agent must leave this device alone right now, or None."""
        device = self.home.find(entity_id)
        if device in self.home.others:
            return "not handed to the agent"
        if device is None:
            return "not a device the agent may control"
        if not self.ownership_known:
            return "still checking which automations control what"
        if device.owners:
            return "controlled by " + ", ".join(device.owners)
        if device.area is None and device.kind != "other":
            return "needs a room first"
        if device.control == "never":
            return "automatic control is off for this device"
        if device.area:
            room, period = self.rules_for(self.home.rooms[device.area])
            if not room["enabled"]:
                return "automatic control is off for this room"
            if period and period["pause"]:
                return "paused by the room's schedule"
        pause = self.store.value("pause_fans_entity")
        if device.kind == "fan" and pause and self.states.get(pause, {}).get("state") == "on":
            return "automatic fans are paused"
        now = time.time()
        if self.hold.get(entity_id, 0) > now:
            return "changed by hand recently"
        sent = self.sent.get(entity_id, ())
        if sent and now - sent[-1] < MIN_GAP:
            return "just changed"
        if sum(now - t < 3600 for t in sent) >= self.store.value("max_per_hour"):
            return "too many changes this hour"
        return None

    def rules_for(self, room: Room) -> tuple[dict, dict | None]:
        """The room's settings and the part of its schedule that applies now."""
        rules = self.store.room(room.area, room.name)
        return rules, active_period(rules["periods"], datetime.now(self.zone))

    def settings_for(self, room: Room) -> Settings:
        rules = self.store.room(room.area, room.name)
        return Settings(**{k: rules[k] for k in Settings.__dataclass_fields__})

    def goal_for(self, room: Room) -> dict:
        """The AI's wishes for the room, with the person's schedule on top."""
        rules, period = self.rules_for(room)
        fresh = time.time() - self.plan_at < PLAN_LIFE
        goal = dict(self.plan.get("rooms", {}).get(room.name, {})) if fresh and rules["ai"] else {}
        for key, name in (("comfort_temp", "comfort_temp"), ("light_level", "fixed_level")):
            if period and key in period:
                goal[name] = period[key]
        return goal

    async def apply(self, action: Action) -> None:
        reason = self.blocked(action.entity_id)
        state = self.states.get(action.entity_id)
        if reason or not state or state["state"] in DEAD:
            return
        device = self.home.find(action.entity_id)
        if device.control == "off_only" and not (action.service.endswith("turn_off") or action.data.get("hvac_mode") == "off"):
            return
        room = self._room_name(device)
        last = self.last.get(action.entity_id)
        if (last and state["state"] == "on" and "percentage" in action.data and "percentage" in last.data
                and abs(action.data["percentage"] - last.data["percentage"]) < 12):
            return  # the fan rounded our last speed to one it supports
        name = state["attributes"].get("friendly_name", action.entity_id)
        text = describe(action)
        if self.mode != "act":
            self.note(name, f"Would {text}", action.reason, "would", room)
            return
        domain, service = action.service.split(".")
        self.sent.setdefault(action.entity_id, deque(maxlen=50)).append(time.time())
        self.last[action.entity_id] = action
        try:
            result = await self.ha.call(domain, service, action.data, action.entity_id)
            self.contexts.append(result["context"]["id"])
            self.note(name, text[0].upper() + text[1:], action.reason, room=room)
        except Exception as err:
            self.note(name, f"Could not {text}", str(err) or type(err).__name__, "failed", room)

    async def tick(self) -> None:
        now = datetime.now(self.zone)
        for room in self.home.rooms.values():
            for action in decide(room, self.states, now, self.settings_for(room), self.read(room, now),
                                 self.goal_for(room)):
                await self.apply(action)

    def read(self, room: Room, now: datetime) -> Reading:
        return read_room(room, self.states, now, self.settings_for(room), self.seen, self.started)

    def summary(self) -> dict:
        now = datetime.now(self.zone)
        rooms = {}
        for room in self.home.rooms.values():
            reading = self.read(room, now)
            rooms[room.name] = {
                "temperature": reading.temperature, "humidity": reading.humidity, "lux": reading.lux,
                "occupied": reading.occupied, "dark": reading.dark, "comfort_temp": self.settings_for(room).comfort_temp,
                "devices": [{"name": d.name, "type": d.kind, "state": self.states.get(d.entity_id, {}).get("state")}
                            for d in room.devices]}
        weather = self.states.get(self.home.weather or "")
        return {"local_time": now.strftime("%A %H:%M"), 
                "weather": weather and {"condition": weather["state"], "temperature": weather["attributes"].get("temperature"),
                                        "humidity": weather["attributes"].get("humidity")},
                "rooms": rooms,
                "opt_in_devices": [{"entity_id": d.entity_id, "name": d.name,
                                    "state": self.states.get(d.entity_id, {}).get("state")}
                                   for d in self.home.devices() if d.kind == "other"]}

    async def review(self) -> None:
        self.plan_try = time.time()
        plan, by, self.ai_errors = await self.planner.plan(
            self.summary(), {r.name for r in self.home.rooms.values() if self.store.room(r.area, r.name)["ai"]},
            {d.entity_id for d in self.home.devices() if d.kind == "other"})
        if plan is None:
            return
        self.plan, self.plan_at, self.plan_by = plan, time.time(), by
        self.note("AI review", f"Checked the home with {by}", "; ".join(plan["notes"]) or "nothing to report", "ai")
        for item in plan["actions"]:
            await self.apply(Action(**item))

    def review_soon(self) -> None:
        self.plan_try = 0.0
        self._wake.set()

    async def find_local_ai(self, whole_network: bool) -> list[dict]:
        addresses, own = [], set()
        if whole_network:
            adapters = (await self.ha.send("network"))["adapters"]
            addresses = [f"{ip['address']}/{ip['network_prefix']}" for a in adapters if a["enabled"] for ip in a["ipv4"]]
            own = {ip["address"] for a in adapters for ip in a["ipv4"]}
        return await self.services.discover(addresses, own)

    # Main loops

    async def _loop(self) -> None:
        refreshed = 0.0
        review: asyncio.Task | None = None
        try:
            while True:
                if self._stale or not self.ownership_known or time.time() - refreshed > REDISCOVER:
                    await self.refresh()
                    refreshed = time.time()
                await self.tick()
                due = time.time() - self.plan_try > self.store.value("ai_interval_minutes") * 60
                if due and self.planner.providers() and (review is None or review.done()):
                    # In the background: a slow AI must never delay the local rules.
                    review = asyncio.create_task(self.review())
                self.save()
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), TICK)
                    await asyncio.sleep(1)
                except TimeoutError:
                    pass
        finally:
            if review:
                review.cancel()

    async def run(self, session, url: str, token: str) -> None:
        self.services.session = session
        while True:
            tasks = []
            try:
                self.ha = HomeAssistant(session, url, token)
                self.planner = Planner(self.services, lambda: self.store.value("use_home_assistant_ai"), self.ha)
                await self.ha.connect()
                listener = asyncio.create_task(self.ha.listen(self.on_event))
                tasks.append(listener)
                for event in ("state_changed", "entity_registry_updated", "device_registry_updated",
                              "area_registry_updated", "automation_reloaded"):
                    await self.ha.send("subscribe_events", event_type=event)
                self.states = {s["entity_id"]: s for s in await self.ha.send("get_states")}
                self.zone = ZoneInfo((await self.ha.send("get_config"))["time_zone"])
                self.ownership_known, self.connected = False, True
                self.started = datetime.now(self.zone)
                log.info("Connected to Home Assistant, %d entities, mode: %s", len(self.states), self.mode)
                loop = asyncio.create_task(self._loop())
                tasks.append(loop)
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                log.warning("Home Assistant closed the connection")
            except Exception as err:
                log.warning("Lost Home Assistant (%s), trying again", str(err) or type(err).__name__)
            finally:
                self.connected = False
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if self.ha and self.ha._ws:
                    await self.ha._ws.close()
            await asyncio.sleep(15)

    def view(self) -> dict:
        now, at = datetime.now(self.zone), time.time()

        def device(d) -> dict:
            state = self.states.get(d.entity_id, {})
            values, offline = state.get("attributes", {}), state.get("state") in DEAD
            brightness = values.get("brightness")
            held = self.hold.get(d.entity_id, 0)
            return {"id": d.entity_id, "name": d.name, "kind": d.kind, "domain": d.domain, "area": d.area,
                    "state": state.get("state"), "offline": offline, "status": "offline" if offline else self.blocked(d.entity_id),
                    "owners": d.owners, "hold": held if held > at else None, "included": d not in self.home.others,
                    "percentage": values.get("percentage"), "has_speed": bool(values.get("supported_features", 0) & 1),
                    "brightness": None if brightness is None else round(brightness / 2.55),
                    "colour_modes": values.get("supported_color_modes") or [], "kelvin": values.get("color_temp_kelvin"),
                    "kelvins": [values.get("min_color_temp_kelvin") or 2000, values.get("max_color_temp_kelvin") or 6500],
                    "modes": values.get("hvac_modes") or [], "target": values.get("temperature"),
                    "targets": [values.get("min_temp") or 16, values.get("max_temp") or 30],
                    "measured": values.get("current_temperature"), "position": values.get("current_position")}

        def sensor(entity_id: str, use: str, area: str | None, used: bool = True) -> dict:
            state = self.states.get(entity_id, {})
            values = state.get("attributes", {})
            return {"id": entity_id, "name": values.get("friendly_name", entity_id), "use": use, "area": area, "used": used,
                    "state": state.get("state"), "unit": values.get("unit_of_measurement", ""),
                    "offline": state.get("state") in DEAD}

        rooms, sensors = [], []
        for room in self.home.rooms.values():
            r, (rules, period) = self.read(room, now), self.rules_for(room)
            goal = self.goal_for(room)
            for use in ("temperature", "humidity", "lux", "presence", "unused"):
                sensors += [sensor(s, use, room.area, use != "unused") for s in getattr(room, use)]
            rooms.append({"id": room.area, "name": room.name, "temperature": r.temperature, "humidity": r.humidity,
                          "lux": r.lux, "occupied": r.occupied, "dark": r.dark, "asleep": r.asleep,
                          "enabled": rules["enabled"], "period": period, "comfort": goal.get("comfort_temp", rules["comfort_temp"]),
                          "ai_reason": goal.get("reason", "")})
        weather = self.states.get(self.home.weather or "")
        return {"mode": self.mode, "connected": self.connected, "rooms": rooms, "sensors": sensors + [
                    sensor(s, "needs a room", None) for s in self.home.unplaced_sensors],
                "devices": [device(d) for d in self.home.devices() + self.home.others],
                "weather": weather and {"state": weather["state"], "temperature": weather["attributes"].get("temperature")},
                "ai": {"by": self.plan_by, "at": self.plan_at or None, "errors": self.ai_errors,
                       "notes": self.plan.get("notes", [])}}


def describe(action: Action) -> str:
    service, data = action.service.split(".")[1], action.data
    if "percentage" in data:
        return f"set speed to {data['percentage']}%"
    if "hvac_mode" in data:
        return f"set to {data['hvac_mode']}" + (f" at {data['temperature']} °C" if "temperature" in data else "")
    if "brightness_pct" in data:
        return f"turn on at {data['brightness_pct']}% brightness"
    if "color_temp_kelvin" in data:
        return f"change the colour to {data['color_temp_kelvin']} K"
    return service.replace("_", " ") + (f" {data}" if data else "")
