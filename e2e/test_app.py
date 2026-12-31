"""The built app next to a real Home Assistant, on a network laid out like Supervisor's."""

import asyncio
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import aiohttp
import pytest
import yaml
from playwright.sync_api import sync_playwright

IMAGE = os.environ.get("APP_IMAGE", "aetosone-ai-agent:test")
HA_IMAGE = os.environ.get("HA_IMAGE", "homeassistant/home-assistant:stable")
CONFIG = yaml.safe_load((Path(__file__).parents[1] / "aetosone_ai_agent" / "config.yaml").read_text())
NETWORK, HA, APP, DATA = "aetosone-e2e", "aetosone-e2e-ha", "aetosone-e2e-app", "aetosone-e2e-data"
# Supervisor's own addresses: the dashboard only answers to the gateway, 172.30.32.2.
SUBNET, GATEWAY, HA_IP, APP_IP = "172.30.32.0/23", "172.30.32.2", "172.30.32.10", "172.30.33.1"
HA_URL, APP_URL = f"http://{HA_IP}:8123", f"http://{APP_IP}:8099"
FAN, TEMPERATURE, MOTION = "fan.living_room_fan", "sensor.outside_temperature", "binary_sensor.movement_backyard"


def docker(*args, check=True):
    done = subprocess.run(["docker", *args], capture_output=True, text=True)
    assert not check or done.returncode == 0, done.stderr
    return done.stdout + done.stderr


def http(url, data=None, token=None, form=False):
    body = None if data is None else data.encode() if form else json.dumps(data).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded" if form else "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(urllib.request.Request(url, body, headers), timeout=10) as answer:
        return json.loads(answer.read() or b"null")


def until(check, seconds=60, what="condition"):
    end, last = time.time() + seconds, None
    while time.time() < end:
        try:
            if found := check():
                return found
        except (OSError, KeyError, StopIteration) as err:
            last = err
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what}: {last}\n{docker('logs', '--tail', '40', APP, check=False)}")


def clean():
    docker("rm", "-f", APP, HA, check=False)
    docker("volume", "rm", DATA, check=False)
    docker("network", "rm", NETWORK, check=False)


async def prepare(token):
    """Hand the demo fan to the agent and put it in one room with a temperature and a motion sensor."""
    async with aiohttp.ClientSession() as session, session.ws_connect(HA_URL + "/api/websocket") as ws:
        await ws.receive_json()
        await ws.send_json({"type": "auth", "access_token": token})
        assert (await ws.receive_json())["type"] == "auth_ok"
        ids = iter(range(1, 100))

        async def send(**message):
            await ws.send_json({"id": next(ids), **message})
            answer = await ws.receive_json()
            assert answer["success"], answer
            return answer["result"]

        area = (await send(type="config/area_registry/create", name="Test room"))["area_id"]
        label = (await send(type="config/label_registry/create", name="aetosone_ai"))["label_id"]
        assert label == "aetosone_ai"
        for entity in (FAN, TEMPERATURE, MOTION):
            entry = await send(type="config/entity_registry/update", entity_id=entity, labels=[label])
            # Home Assistant takes the room of an entity that is its device's main one from the device.
            if device_id := entry["entity_entry"]["device_id"]:
                await send(type="config/device_registry/update", device_id=device_id, area_id=area)
            else:
                await send(type="config/entity_registry/update", entity_id=entity, area_id=area)


@pytest.fixture(scope="module")
def token(tmp_path_factory):
    clean()
    config = tmp_path_factory.mktemp("ha")
    (config / "configuration.yaml").write_text("frontend:\nconfig:\ndemo:\n")
    try:
        docker("network", "create", "--subnet", SUBNET, "--gateway", GATEWAY, NETWORK)
        docker("run", "-d", "--name", HA, "--network", NETWORK, "--ip", HA_IP, "-v", f"{config}:/config", HA_IMAGE)
        until(lambda: http(HA_URL + "/api/onboarding"), 240, "Home Assistant")
        code = http(HA_URL + "/api/onboarding/users", {"client_id": HA_URL + "/", "name": "Test", "username": "test",
                                                        "password": "only-for-this-test", "language": "en"})["auth_code"]
        token = http(HA_URL + "/auth/token", f"grant_type=authorization_code&code={code}&client_id={HA_URL}/",
                     form=True)["access_token"]
        until(lambda: http(f"{HA_URL}/api/states/{FAN}", token=token), 120, "the demo devices")
        asyncio.run(prepare(token))
        docker("run", "-d", "--name", APP, "--network", NETWORK, "--ip", APP_IP, "-v", f"{DATA}:/data",
               "-e", f"HA_URL=ws://{HA_IP}:8123/api/websocket", "-e", f"SUPERVISOR_TOKEN={token}", IMAGE)
        until(lambda: http(APP_URL + "/health")["connected"], 60, "the agent to connect")
        until(lambda: device()["status"] is None, 60, "the fan to be ready")
        yield token
    finally:
        print(docker("logs", APP, check=False))
        clean()


def device():
    return next(d for d in http(APP_URL + "/api/view")["devices"] if d["id"] == FAN)


def fan(token):
    return http(f"{HA_URL}/api/states/{FAN}", token=token)["state"]


def set_state(token, entity, state):
    now = http(f"{HA_URL}/api/states/{entity}", token=token)
    http(f"{HA_URL}/api/states/{entity}", {"state": state, "attributes": now["attributes"]}, token)


def test_image_matches_the_app_config():
    labels = json.loads(docker("inspect", "--format", "{{json .Config.Labels}}", IMAGE))
    assert labels["io.hass.version"] == CONFIG["version"]
    assert labels["io.hass.arch"] in CONFIG["arch"]


def test_the_health_check_works(token):
    state = until(lambda: docker("inspect", "--format", "{{.State.Health.Status}}", APP).strip() != "starting"
                  and docker("inspect", "--format", "{{json .State.Health}}", APP), 45, "the health check")
    assert json.loads(state)["Status"] == "healthy", state


def test_only_the_gateway_reaches_the_dashboard(token):
    ask = f"import urllib.request; urllib.request.urlopen('{APP_URL}/api/view')"
    assert "403" in docker("run", "--rm", "--network", NETWORK, IMAGE, "python3", "-c", ask, check=False)


def test_it_finds_the_room(token):
    view = http(APP_URL + "/api/view")
    assert [r["name"] for r in view["rooms"] if r["name"] == "Test room"]
    assert device()["included"] and view["mode"] == "watch"


def test_watching_then_controlling(token):
    http(f"{HA_URL}/api/services/fan/turn_off", {"entity_id": FAN}, token)
    http(f"{APP_URL}/api/entity/{FAN}/hold", {"minutes": 0})
    set_state(token, MOTION, "on")
    set_state(token, TEMPERATURE, "33")
    until(lambda: [e for e in http(APP_URL + "/api/log")["log"] if e["kind"] == "would"], 90, "a suggestion")
    assert fan(token) == "off", "watch-only mode must not touch a device"
    http(APP_URL + "/api/mode", {"mode": "act"})
    until(lambda: fan(token) == "on", 90, "the agent to start the fan")


def test_a_command_from_the_dashboard(token):
    http(f"{APP_URL}/api/entity/{FAN}/command", {"do": "off"})
    until(lambda: fan(token) == "off", 20, "the fan to stop")
    with pytest.raises(urllib.error.HTTPError) as refused:
        http(f"{APP_URL}/api/entity/{FAN}/command", {"do": "explode"})
    assert refused.value.code == 400


def test_the_dashboard_in_a_browser(token):
    problems = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM") or None, args=["--no-proxy-server"])
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.goto(APP_URL)
        page.get_by_role("heading", name="Test room").wait_for()
        for tab in ("Devices", "Rules", "AI providers", "Activity", "Rooms"):
            page.get_by_role("tab", name=tab, exact=True).click()
            credit = page.get_by_role("link", name="www.aetostechlabs.com")
            assert credit.is_visible() and "Powered by" in page.locator("footer").inner_text()
            assert credit.get_attribute("href") == "https://www.aetostechlabs.com"
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"{tab} is wider than a phone"
        if shot := os.environ.get("SCREENSHOT"):
            page.screenshot(path=shot, full_page=True)
        browser.close()
    assert not problems


def test_choices_survive_a_restart(token):
    http(APP_URL + "/api/settings/general", {"comfort_temp": 24})
    docker("restart", APP)
    until(lambda: http(APP_URL + "/health")["connected"], 60, "the agent to come back")
    assert http(APP_URL + "/api/view")["mode"] == "act"
    assert http(APP_URL + "/api/settings")["general"]["comfort_temp"] == 24


def test_nothing_crashed(token):
    logs = docker("logs", APP)
    assert "Connected to Home Assistant" in logs and not re.search(r"Traceback|ERROR", logs), logs
