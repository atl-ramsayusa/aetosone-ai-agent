"""Rules and limits, plus one full run against a simulated Home Assistant."""

import asyncio
import json
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import aiohttp
import pytest
from aiohttp import web

from agent.__main__ import make_app
from agent.ai import parse_plan
from agent.core import Agent
from agent.model import Device, Home, Room, controlled_by, discover
from agent import providers
from agent.providers import ProviderError, Providers, clean_url, explain
from agent.settings import SettingsError, Store, active_period
from agent.rules import Action, Reading, Settings, decide, read_room

NOW = datetime(2026, 12, 28, 20, 0, tzinfo=timezone.utc)


def st(entity_id, state, **attributes):
    return {"entity_id": entity_id, "state": state, "attributes": attributes,
            "last_changed": NOW.isoformat(), "context": {"id": "someone", "parent_id": None}}


def reading(**kw):
    return Reading(**{"temperature": 28, "humidity": 50, "lux": None, "occupied": True, "dark": True, "asleep": False, **kw})


def one(kind, state, r, goal=None, now=NOW, limits=None, **settings):
    entity_id = state["entity_id"]
    actions = decide(Room("a", "Office", devices=[Device(entity_id, "x", kind, **(limits or {}))]), {entity_id: state}, now,
                     Settings(**settings), r, goal)
    return actions[0] if actions else None


FAN = dict(supported_features=1, percentage_step=20)


def test_fan_follows_temperature():
    speeds = [one("fan", st("fan.a", "off", **FAN), reading(temperature=t)) for t in (26.5, 27.5, 29, 31, 34)]
    assert speeds[0] is None
    values = [a.data["percentage"] for a in speeds[1:]]
    assert values == sorted(values) and values[0] >= 20 and values[-1] == 100


def test_fan_hysteresis_and_empty_room():
    on = st("fan.a", "on", percentage=20, **FAN)
    assert one("fan", on, reading(temperature=26)) is None
    assert one("fan", on, reading(temperature=25)).service == "fan.turn_off"
    assert one("fan", on, reading(occupied=False)).service == "fan.turn_off"
    assert one("fan", on, reading(occupied=None, temperature=35)) is None
    assert one("fan", st("fan.a", "off", **FAN), reading(temperature=None)) is None


def test_ac():
    ac = dict(hvac_modes=["off", "cool", "heat"], min_temp=16, max_temp=30)
    assert one("climate", st("climate.a", "off", **ac), reading(temperature=27)) is None
    action = one("climate", st("climate.a", "off", **ac), reading(temperature=29))
    assert action.data == {"temperature": 26, "hvac_mode": "cool"}
    assert one("climate", st("climate.a", "cool", temperature=26, **ac), reading(temperature=29)) is None
    assert one("climate", st("climate.a", "dry", **ac), reading(temperature=29)) is None
    assert one("climate", st("climate.a", "cool", **ac), reading(occupied=False)).data == {"hvac_mode": "off"}


def test_lights_dim_and_warm_at_night():
    lamp = dict(supported_color_modes=["color_temp"], min_color_temp_kelvin=2000, max_color_temp_kelvin=6500)
    off = st("light.a", "off", **lamp)
    evening = one("light", off, reading())
    night = one("light", off, reading(asleep=True))
    assert evening.data["brightness_pct"] > night.data["brightness_pct"]
    assert evening.data["color_temp_kelvin"] > night.data["color_temp_kelvin"]
    assert one("light", off, reading(asleep=True), sleep_lights=False) is None
    assert one("light", off, reading(dark=False)) is None
    assert one("ambient", off, reading()).data["brightness_pct"] == 32
    assert one("ambient", off, reading(), {"ambient": False}) is None
    assert one("light", off, reading(), {"light_level": 40}).data["brightness_pct"] == 40


def test_switch_light():
    assert one("light", st("switch.a", "off"), reading()).service == "switch.turn_on"
    assert one("light", st("switch.a", "on"), reading(occupied=False)).service == "switch.turn_off"
    assert one("light", st("switch.a", "on"), reading()) is None


def test_room_is_not_called_empty_right_after_a_restart():
    room, states = Room("a", "Office", presence=["binary_sensor.m"]), {"binary_sensor.m": st("binary_sensor.m", "off")}
    read = lambda seen, started: read_room(room, states, NOW, Settings(), seen, started).occupied  # noqa: E731
    assert read({}, NOW - timedelta(minutes=5)) is None
    assert read({}, NOW - timedelta(minutes=31)) is False
    assert read({"binary_sensor.m": NOW - timedelta(minutes=10)}, NOW - timedelta(hours=5)) is True
    states["binary_sensor.m"]["state"] = "unavailable"
    assert read({}, NOW - timedelta(hours=5)) is None


STATES = {s["entity_id"]: s for s in [
    st("light.living_room", "on", friendly_name="Living room"),
    st("light.new_lamp", "off", friendly_name="New lamp", supported_color_modes=["brightness"]),
    st("fan.one", "off", friendly_name="Fan one", **FAN),
    st("fan.two", "off", friendly_name="Fan two", **FAN),
    st("switch.tube", "off", friendly_name="Desk tube light"),
    st("switch.pump", "off", friendly_name="Planter pump"),
    st("light.grow", "off", friendly_name="Smart planter Light"),
    st("lock.front", "locked", friendly_name="Front"),
    st("cover.garage", "closed", friendly_name="Garage", device_class="garage"),
    st("switch.heater", "off", friendly_name="Heater"),
    st("sensor.t", "31", device_class="temperature", unit_of_measurement="°C"),
    st("binary_sensor.m", "on", device_class="motion", friendly_name="Motion"),
    st("sun.sun", "below_horizon", elevation=-20),
    st("automation.a", "on", friendly_name="Fan automation"),
    st("automation.b", "off", friendly_name="Old automation"),
]}


def entry(entity_id, platform="tuya", area="office", labels=()):
    return {"entity_id": entity_id, "platform": platform, "area_id": area, "device_id": None,
            "labels": list(labels), "entity_category": None, "hidden_by": None}


ENTITIES = [entry("light.new_lamp"), entry("fan.one"), entry("fan.two"), entry("switch.tube", area=None),
            entry("switch.pump"), entry("light.grow"), entry("lock.front", labels=["aetosone_ai"]),
            entry("cover.garage", labels=["aetosone_ai"]), entry("switch.heater", labels=["aetosone_ai"]),
            entry("sensor.t"), entry("binary_sensor.m")]
AREAS = [{"area_id": "office", "name": "Office"}]
AUTOMATIONS = {
    "automation.a": {"triggers": [{"entity_id": "fan.two"}], "actions": [{"target": {"entity_id": "fan.one"}}]},
    "automation.b": {"actions": [{"target": {"entity_id": "fan.two"}}]},
}


def test_discovery_finds_only_real_and_safe_devices():
    home = discover(STATES, ENTITIES, [], AREAS)
    assert {d.entity_id: d.kind for d in home.rooms["office"].devices} == {
        "light.new_lamp": "light", "fan.one": "fan", "fan.two": "fan", "switch.heater": "other"}
    assert [d.entity_id for d in home.unplaced] == ["switch.tube"]
    assert home.virtual == ["light.living_room"]


def test_ownership():
    owns = lambda config, scripts=None: controlled_by(config, scripts or {}, STATES, ENTITIES, [], AREAS)  # noqa: E731
    assert owns(AUTOMATIONS["automation.a"]) == {"fan.one"}
    assert owns({"use_blueprint": {"input": {"fan": "fan.two"}}}) == {"fan.two"}
    assert "light.new_lamp" in owns({"actions": [{"target": {"area_id": "office"}}]})
    assert "fan.two" in owns({"actions": [{"action": "script.x"}]}, {"script.x": {"sequence": [{"target": {"entity_id": ["fan.two"]}}]}})
    assert owns({"action": [{"data": {"entity_id": "{{ 'fan.one' }}"}}]}) == {"fan.one"}


def test_ai_answer_is_limited():
    plan = parse_plan("```json\n" + json.dumps({
        "rooms": {"Office": {"comfort_temp": 5, "light_level": 900, "light_kelvin": "hot"}, "Attic": {"comfort_temp": 25}},
        "actions": [{"entity_id": "lock.front", "service": "lock.unlock"},
                    {"entity_id": "switch.heater", "service": "homeassistant.restart"},
                    {"entity_id": "switch.heater", "service": "switch.turn_off", "data": {"entity_id": "all"}, "reason": "ok"}],
        "notes": ["hello"]}) + "\n```", {"Office"}, {"switch.heater"})
    assert plan["rooms"] == {"Office": {"comfort_temp": 23.0, "light_level": 100, "reason": ""}}
    assert plan["actions"] == [{"entity_id": "switch.heater", "service": "switch.turn_off", "data": {}, "reason": "ok"}]
    with pytest.raises(ValueError):
        parse_plan("sorry", set(), set())


def make_agent(tmp_path):
    agent = Agent(tmp_path)
    agent.home = Home(rooms={"o": Room("o", "Office", devices=[Device("fan.two", "Fan two", "fan", "o")])})
    agent._controllable = frozenset({"fan.two"})
    agent.ownership_known = True
    return agent


def change(old, new):
    return {"event_type": "state_changed", "data": {"entity_id": "fan.two", "old_state": st("fan.two", old), "new_state": st("fan.two", new)}}


def test_limits(tmp_path):
    agent = make_agent(tmp_path)
    assert agent.blocked("fan.two") is None
    assert agent.blocked("lock.front")
    agent.states["input_boolean.pause_automatic_fans"] = st("input_boolean.pause_automatic_fans", "on")
    assert "paused" in agent.blocked("fan.two")
    agent.states.clear()
    agent.sent["fan.two"] = deque(time.time() - 100 * i for i in range(12, 0, -1))
    assert "too many" in agent.blocked("fan.two")
    agent.sent.clear()
    agent.ownership_known = False
    assert agent.blocked("fan.two")


def test_a_person_always_wins(tmp_path):
    agent = make_agent(tmp_path)
    agent.sent["fan.two"], agent.last["fan.two"] = deque([time.time() - 5]), Action("fan.two", "fan.turn_on", {}, "")
    agent.on_event(change("off", "on"))
    assert "fan.two" not in agent.hold
    agent.on_event(change("on", "off"))  # seconds after our own start
    assert "by hand" in agent.blocked("fan.two")


def test_reconnecting_device_is_not_a_person(tmp_path):
    agent = make_agent(tmp_path)
    agent.on_event(change("unavailable", "on"))
    assert not agent.hold


async def fake_home_assistant(calls, sockets):
    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        sockets.append(ws)
        await ws.send_json({"type": "auth_required"})
        assert (await ws.receive_json())["access_token"] == "token"
        await ws.send_json({"type": "auth_ok"})
        async for message in ws:
            m = message.json()
            result = None
            if m["type"] == "get_states":
                result = list(STATES.values())
            elif m["type"] == "get_config":
                result = {"time_zone": "Asia/Kolkata"}
            elif m["type"] == "config/entity_registry/list":
                result = ENTITIES
            elif m["type"] == "config/device_registry/list":
                result = []
            elif m["type"] == "config/area_registry/list":
                result = AREAS
            elif m["type"] == "automation/config":
                result = {"config": AUTOMATIONS[m["entity_id"]]}
            elif m["type"] == "call_service":
                calls.append(m)
                result = {"context": {"id": f"ctx{len(calls)}"}}
                if m["domain"] == "ai_task":
                    result["response"] = {"data": json.dumps({"notes": ["all fine"]})}
            await ws.send_json({"id": m["id"], "type": "result", "success": True, "result": result})
        return ws

    app = web.Application()
    app.router.add_get("/ws", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{runner.addresses[0][1]}/ws"


async def until(check):
    for _ in range(100):
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


async def test_full_run(tmp_path, monkeypatch):
    calls, sockets = [], []
    runner, url = await fake_home_assistant(calls, sockets)
    agent = Agent(tmp_path)
    async with aiohttp.ClientSession() as session:
        task = asyncio.create_task(agent.run(session, url, "token"))
        await until(lambda: agent.plan and agent.log)
        await until(lambda: any(e["who"] == "Fan two" for e in agent.log))
        assert {c["domain"] for c in calls} == {"ai_task"}, "watch mode must not touch devices"
        assert agent.view()["ai"]["notes"] == ["all fine"]

        agent.set_mode("act")
        await until(lambda: len([c for c in calls if c["domain"] != "ai_task"]) >= 2)
        targets = {c["target"]["entity_id"] for c in calls if c["domain"] != "ai_task"}
        assert targets == {"fan.two", "light.new_lamp"}, "fan.one belongs to an automation"

        # The dashboard is closed to everyone except Home Assistant.
        web_runner = web.AppRunner(make_app(agent))
        await web_runner.setup()
        await web.TCPSite(web_runner, "127.0.0.1", 0).start()
        base = f"http://127.0.0.1:{web_runner.addresses[0][1]}"
        assert (await session.get(base + "/api/view")).status == 403
        assert (await session.get(base + "/health")).status == 200
        monkeypatch.setenv("INGRESS_GATEWAY", "127.0.0.1")
        assert (await (await session.get(base + "/api/view")).json())["mode"] == "act"
        assert (await session.post(base + "/api/mode", json={"mode": "watch"})).status == 200
        assert (await session.post(base + "/api/mode", json={"mode": "boom"})).status == 400
        bad = await session.post(base + "/api/providers", json={"url": "nope"})
        assert bad.status == 400 and "http" in (await bad.json())["error"]
        ai, ai_url, _ = await ai_server(["m1", "m2"], answer="ready")
        saved = await (await session.post(base + "/api/providers", json={"url": ai_url + "/v1", "key": "hidden"})).json()
        assert saved["models"] == [{"group": "Models", "models": ["m1", "m2"]}]
        assert (await session.post(f"{base}/api/providers/{saved['id']}/model", json={"model": "m2"})).status == 200
        stored = Providers(tmp_path / "providers.json").view()[0]
        assert stored["model"] == "m2" and stored["models"] == saved["models"]
        down = await (await session.post(base + "/api/providers", json={"url": "http://127.0.0.1:9/v1"})).json()
        assert down["id"] and "connect" in down["error"], "a failed test keeps the entry and says why"
        await ai.cleanup()

        # A person's command works in watch mode, and for a device an automation controls.
        before = len(calls)
        assert (await session.post(base + "/api/entity/fan.one/command", json={"do": "speed", "value": 40})).status == 200
        assert (calls[-1]["service"], calls[-1]["service_data"]) == ("set_percentage", {"percentage": 40})
        for entity, body in (("lock.front", {"do": "on"}), ("cover.garage", {"do": "open"}), ("fan.one", {"do": "speed", "value": 900}),
                             ("fan.one", {"do": "restart"}), ("fan.one", {})):
            assert (await session.post(f"{base}/api/entity/{entity}/command", json=body)).status == 400
        assert len(calls) == before + 1
        assert (await session.post(base + "/api/entity/switch.tube/area", json={"area": "office"})).status == 200
        assert (await session.post(base + "/api/entity/lock.front/area", json={"area": "office"})).status == 400
        assert (await session.post(base + "/api/settings/room/office", json={"comfort_temp": 24, "enabled": False})).status == 200
        assert "this room" in agent.blocked("fan.two")
        bad = await session.post(base + "/api/settings/general", json={"comfort_temp": 90})
        assert bad.status == 400 and "20 to 30" in (await bad.json())["error"]
        assert (await (await session.get(base + "/api/settings")).json())["effective"]["office"]["comfort_temp"] == 24
        assert "hidden" not in await (await session.get(base + "/api/providers")).text()
        assert (await session.delete(base + "/api/providers/" + saved["id"])).status == 200
        assert agent.mode == "watch"
        await web_runner.cleanup()
        task.cancel()
    await runner.cleanup()
    assert Agent(tmp_path).mode == "watch"


async def ai_server(models, answer=None, ollama=None):
    """A stand-in for an AI service. Records what it was sent."""
    got = []

    async def handler(request):
        got.append((request.path, request.headers.get("Authorization"), await request.text()))
        if request.path == "/v1/models":
            return web.json_response({"data": [{"id": m} for m in models]})
        if request.path == "/v1/chat/completions":
            if answer is None:
                return web.json_response({"error": {"message": "no credit"}}, status=402)
            return web.json_response({"choices": [{"message": {"content": answer}}]})
        if ollama and request.path in ollama:
            return web.json_response(ollama[request.path])
        return web.Response(status=404)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    return runner, f"http://127.0.0.1:{runner.addresses[0][1]}", got


def test_provider_list(tmp_path):
    store = Providers(tmp_path / "p.json")
    first = store.put({"name": "One", "url": "https://one.example/v1", "key": "secret"})
    second = store.put({"name": "Two", "url": "http://192.168.1.4:1234"})
    assert second["url"] == "http://192.168.1.4:1234/v1"
    assert "secret" not in json.dumps(store.view())
    assert (tmp_path / "p.json").stat().st_mode & 0o077 == 0
    store.put({"id": first["id"], "name": "One", "url": "https://one.example/v2"})
    assert store.get(first["id"])["key"] == "secret", "an empty key field keeps the saved key"
    store.put({"id": first["id"], "name": "One", "url": "https://evil.example/v1"})
    assert store.get(first["id"])["key"] == "", "a key never follows to another address"
    store.move_up(second["id"])
    assert [p["name"] for p in Providers(tmp_path / "p.json").view()] == ["Two", "One"]
    store.remove(second["id"])
    assert len(store.items) == 1
    for bad in ("", "ftp://x", "file:///etc/passwd", "https://user:pw@x.example"):
        with pytest.raises(ProviderError):
            clean_url(bad)
    assert "secret" not in explain(500, json.dumps({"error": {"message": "bad secret"}}), "secret")


async def test_models_and_fallback(tmp_path, monkeypatch):
    cloud, cloud_url, _ = await ai_server([], ollama={"/api/tags": {"models": [{"name": "big"}, {"name": "gpt-oss:20b"}, {"name": "gpt-oss:120b"}]}})
    monkeypatch.setattr(providers, "OLLAMA_CATALOGUE", cloud_url + "/api/tags")
    plain, plain_url, sent = await ai_server(["b-model", "a-model"])
    ollama, ollama_url, _ = await ai_server([], answer='{"notes": ["from backup"]}', ollama={
        "/api/tags": {"models": [{"name": "qwen3:4b"}, {"name": "llama3:8b"},
                                 {"name": "gpt-oss:20b-cloud", "remote_host": "https://ollama.com", "remote_model": "gpt-oss:20b"}]},
        "/api/ps": {"models": [{"name": "llama3:8b"}]}, "/api/version": {"version": "1"}})
    async with aiohttp.ClientSession() as session:
        agent = Agent(tmp_path)
        agent.services.session = session
        store = agent.services
        main = store.put({"name": "Main", "url": plain_url, "key": "k1"})
        backup = store.put({"name": "Backup", "url": ollama_url})
        assert await store.models(main["id"]) == [{"group": "Models", "models": ["a-model", "b-model"]}]
        assert sent[-1][1] == "Bearer k1"
        assert [g["models"] for g in await store.models(backup["id"])] == [
            ["llama3:8b"], ["qwen3:4b"], ["big:cloud", "gpt-oss:120b-cloud", "gpt-oss:20b-cloud"]]
        with pytest.raises(ProviderError, match="Choose a model"):
            await store.test(main["id"])

        main["model"], backup["model"] = "a-model", "llama3:8b"
        with pytest.raises(ProviderError, match="credit"):
            await store.test(main["id"])
        assert "Works" in await store.test(backup["id"])
        assert [(p["ok"], p["message"]) for p in store.view()] == [(False, "This account needs credit or a plan."), (True, "")]

        from agent.ai import Planner
        agent.planner = Planner(store, lambda: False, None)
        await agent.review()
        assert agent.plan_by == "Backup (llama3:8b)" and agent.plan["notes"] == ["from backup"]
        assert "Main (a-model)" in agent.ai_errors[0]

        # Finding servers: the app's fixed name points at the stand-in here.
        monkeypatch.setattr(providers, "OLLAMA_APP", "127.0.0.1")
        monkeypatch.setattr(providers, "LOCAL_PORTS", {})
        assert await store.discover([]) == []
    for runner in (cloud, plain, ollama):
        await runner.cleanup()


async def test_own_ollama_is_listed_once(tmp_path, monkeypatch):
    store = Providers(tmp_path / "p.json")

    async def probe(host, port):
        return {"name": host, "url": f"http://{host}:{port}/v1"} if port == 11434 else None

    monkeypatch.setattr(store, "_probe", probe)
    found = await store.discover(["192.168.1.0/30"], {"192.168.1.1"})
    assert [f["name"] for f in found] == [providers.OLLAMA_APP, "192.168.1.2"]


async def test_local_port_probe(tmp_path, monkeypatch):
    runner, url, _ = await ai_server(["phi"])
    port = int(url.rsplit(":", 1)[1])
    monkeypatch.setattr(providers, "LOCAL_PORTS", {port: "LM Studio"})
    async with aiohttp.ClientSession() as session:
        store = Providers(tmp_path / "p.json", session)
        found = [{"name": "LM Studio at 127.0.0.1", "url": url + "/v1"}]
        assert await store.discover(["127.0.0.1/32"]) == found
        store.put(found[0])
        assert await store.discover(["127.0.0.1/32"]) == [], "already in the list"
        assert await store.discover(["10.0.0.0/8"]) == [], "never scans a large network"
    await runner.cleanup()


def test_limits_of_one_device():
    hot = reading(temperature=36)
    assert one("fan", st("fan.a", "off", **FAN), hot, limits={"high": 60}).data["percentage"] == 60
    assert one("fan", st("fan.a", "on", percentage=60, **FAN), hot, limits={"high": 60}) is None, "no repeated commands"
    assert one("fan", st("fan.a", "off", **FAN), reading(temperature=27.5), limits={"low": 40}).data["percentage"] == 40
    ac = dict(hvac_modes=["off", "cool"], min_temp=16, max_temp=30)
    assert one("climate", st("climate.a", "off", **ac), hot, limits={"low": 27}).data["temperature"] == 27
    lamp = dict(supported_color_modes=["brightness"])
    assert one("light", st("light.a", "off", **lamp), reading(), limits={"high": 50}).data["brightness_pct"] == 50


def test_schedule():
    night = {"days": [0], "start": "22:00", "end": "06:00"}  # Monday night
    at = lambda day, hour: active_period([night], datetime(2026, 12, day, hour))  # noqa: E731
    assert at(28, 23) and at(29, 5)
    assert not at(28, 5) and not at(29, 23) and not at(29, 6)


def test_settings_are_checked_and_kept(tmp_path):
    store = Store(tmp_path / "s.json")
    period = {"days": [0, 6], "start": "08:00", "end": "10:00", "comfort_temp": "24.5", "light_level": ""}
    store.set_general({"comfort_temp": "25", "ac_start": ""})
    store.set_room("bed", {"fan_start": 2, "comfort_temp": "", "max_per_hour": 30, "periods": [period]})
    store.set_device("fan.a", {"control": "off_only", "high": 60, "low": ""})
    again = Store(tmp_path / "s.json")
    room = again.room("bed", "Bedroom")
    assert (room["comfort_temp"], room["fan_start"], room["ac_start"], room["max_per_hour"]) == (25, 2, 2, 12)
    assert room["sleep_lights"] is False and again.room("x", "Office")["sleep_lights"] is True
    assert room["periods"] == [{"days": [0, 6], "start": "08:00", "end": "10:00", "pause": False, "comfort_temp": 24.5}]
    assert again.devices == {"fan.a": {"control": "off_only", "high": 60}}
    for wrong in ({**period, "end": "08:00"}, {**period, "days": []}, {**period, "comfort_temp": ""}, {**period, "start": "x"}):
        with pytest.raises(SettingsError):
            store.set_room("bed", {"periods": [wrong]})
    with pytest.raises(SettingsError):
        store.set_device("fan.a", {"low": 80, "high": 20})
    store.set_device("fan.a", {"control": "auto"})
    assert store.devices == {}


def test_choices_for_devices_and_sensors():
    home = discover(STATES, ENTITIES, [], AREAS, {
        "switch.pump": {"include": True}, "binary_sensor.m": {"control": "never"}, "light.new_lamp": {"kind": "ambient"},
        "fan.two": {"control": "never", "high": 50}, "lock.front": {"include": True}, "cover.garage": {"include": True}})
    office = home.rooms["office"]
    kinds = {d.entity_id: d.kind for d in office.devices}
    assert kinds["switch.pump"] == "other" and kinds["light.new_lamp"] == "ambient"
    assert "lock.front" not in kinds and "cover.garage" not in kinds, "never handed over"
    assert office.presence == [] and office.unused == ["binary_sensor.m"]
    assert (home.find("fan.two").control, home.find("fan.two").high) == ("never", 50)


async def test_control_choices_schedule_and_hold(tmp_path):
    agent = make_agent(tmp_path)
    device = agent.home.find("fan.two")
    agent.states["fan.two"] = st("fan.two", "off", friendly_name="Fan two", **FAN)
    device.control = "never"
    assert "this device" in agent.blocked("fan.two")
    device.control = "off_only"
    await agent.apply(Action("fan.two", "fan.turn_on", {"percentage": 50}, "hot"))
    assert not agent.log
    await agent.apply(Action("fan.two", "fan.turn_off", {}, "empty"))
    assert agent.log[-1]["kind"] == "would" and agent.log[-1]["room"] == "Office"
    device.control = "auto"
    always = [{"days": list(range(7)), "start": "00:00", "end": "23:59", "pause": False, "comfort_temp": 22, "light_level": 30}]
    agent.plan, agent.plan_at = {"rooms": {"Office": {"comfort_temp": 28, "light_kelvin": 3000}}}, time.time()
    agent.store.set_room("o", {"periods": always})
    assert agent.goal_for(agent.home.rooms["o"]) == {"comfort_temp": 22, "light_kelvin": 3000, "fixed_level": 30}
    agent.store.set_room("o", {"ai": False})
    assert agent.goal_for(agent.home.rooms["o"]) == {}
    agent.store.set_room("o", {"periods": [{**always[0], "pause": True}]})
    assert "schedule" in agent.blocked("fan.two")
    agent.store.set_room("o", {})
    agent.leave_alone("fan.two", 240)
    assert "by hand" in agent.blocked("fan.two") and agent.hold["fan.two"] > time.time() + 14000
    agent.leave_alone("fan.two", 0)
    assert agent.blocked("fan.two") is None


async def test_a_failed_test_of_an_older_entry_says_why(tmp_path, monkeypatch):
    (tmp_path / "providers.json").write_text(json.dumps([{"id": "a", "name": "Old", "url": "http://127.0.0.1:9/v1", "key": "k", "model": ""}]))
    monkeypatch.setenv("INGRESS_GATEWAY", "127.0.0.1")
    agent = Agent(tmp_path)
    runner = web.AppRunner(make_app(agent))
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    async with aiohttp.ClientSession() as session:
        agent.services.session = session
        answer = await session.post(f"http://127.0.0.1:{runner.addresses[0][1]}/api/providers", json={"id": "a", "url": "http://127.0.0.1:9/v1"})
        body = await answer.json()
        assert answer.status == 200 and "connect" in body["error"] and body["models"] == []
    await runner.cleanup()
