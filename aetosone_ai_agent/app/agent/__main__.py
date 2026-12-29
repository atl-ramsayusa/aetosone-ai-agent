"""Starts the agent and its dashboard."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

import aiohttp
from aiohttp import web

from .core import Agent
from .ha import HAError
from .providers import PRESETS, ProviderError
from .settings import SettingsError, fields

INGRESS_GATEWAY = "172.30.32.2"
PAGE = Path(__file__).with_name("dashboard.html")
LOGO = Path(__file__).with_name("logo.png")


@web.middleware
async def only_home_assistant(request: web.Request, handler):
    """Only Home Assistant's own sign-in may reach the dashboard."""
    if request.path != "/health" and request.remote != os.environ.get("INGRESS_GATEWAY", INGRESS_GATEWAY):
        raise web.HTTPForbidden()
    return await handler(request)


def make_app(agent: Agent) -> web.Application:
    async def page(_):
        return web.FileResponse(PAGE, headers={"Cache-Control": "no-cache"})

    async def logo(_):
        return web.FileResponse(LOGO, headers={"Cache-Control": "max-age=86400"})

    async def view(_):
        return web.json_response(agent.view())

    async def health(_):
        return web.json_response({"ok": True, "connected": agent.connected})

    async def mode(request):
        try:
            agent.set_mode((await request.json())["mode"])
        except (ValueError, KeyError, TypeError) as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        return web.json_response({"mode": agent.mode})

    def listing(_=None):
        return web.json_response({"providers": agent.services.view(),
                                  "presets": [{"name": n, "url": u} for n, u in PRESETS]})

    async def providers(_):
        return listing()

    def answers(handler):
        """Faults a person can fix come back as text for the page to show."""
        async def wrapped(request):
            try:
                return await handler(request)
            except (ProviderError, HAError) as err:
                return web.json_response({"error": str(err), "retry": getattr(err, "retry", False)}, status=400)
            except SettingsError as err:
                return web.json_response({"error": str(err)}, status=400)
            except (ValueError, AttributeError, KeyError, TypeError):
                return web.json_response({"error": "The request was not understood"}, status=400)
        return wrapped

    async def save_provider(request):
        """Save the address and key, then test them. The entry stays saved when the test fails."""
        item, answer = agent.services.put(await request.json()), {}
        try:
            await agent.services.connect(item["id"])
        except ProviderError as err:
            answer = {"error": str(err)}
        return web.json_response({"id": item["id"], "models": item["models"], **answer})

    async def choose_model(request):
        agent.services.choose(request.match_info["id"], (await request.json())["model"])
        agent.review_soon()
        return listing()

    async def remove_provider(request):
        agent.services.remove(request.match_info["id"])
        return listing()

    async def move_provider(request):
        agent.services.move_up(request.match_info["id"])
        return listing()

    async def test_provider(request):
        return web.json_response({"message": await agent.services.test(request.match_info["id"])})

    async def find(request):
        return web.json_response({"found": await agent.find_local_ai(request.query.get("network") == "1")})

    async def log(_):
        return web.json_response({"log": list(agent.log)[::-1]})

    async def review(_):
        agent.review_soon()
        return web.json_response({"ok": True})

    async def settings(_):
        return web.json_response({"fields": fields(), **agent.settings_view()})

    async def save_settings(request):
        await agent.change_settings(request.match_info["scope"], request.match_info.get("id", ""), await request.json())
        return web.json_response({"ok": True})

    async def command(request):
        data = await request.json()
        await agent.command(request.match_info["id"], data["do"], data.get("value"))
        return web.json_response({"ok": True})

    async def hold(request):
        agent.leave_alone(request.match_info["id"], (await request.json())["minutes"])
        return web.json_response({"ok": True})

    async def place(request):
        await agent.place(request.match_info["id"], (await request.json())["area"])
        return web.json_response({"ok": True})

    app = web.Application(middlewares=[only_home_assistant])
    app.add_routes([web.get("/", page), web.get("/logo.png", logo), web.get("/api/view", view), web.get("/health", health), web.post("/api/mode", mode),
                    web.get("/api/providers", providers), web.post("/api/providers", answers(save_provider)),
                    web.delete("/api/providers/{id}", answers(remove_provider)),
                    web.post("/api/providers/{id}/up", answers(move_provider)),
                    web.post("/api/providers/{id}/model", answers(choose_model)),
                    web.post("/api/providers/{id}/test", answers(test_provider)),
                    web.post("/api/find", answers(find)), web.get("/api/log", log), web.post("/api/review", review),
                    web.get("/api/settings", settings),
                    web.post("/api/settings/{scope:general}", answers(save_settings)),
                    web.post("/api/settings/{scope:room|device}/{id}", answers(save_settings)),
                    web.post("/api/entity/{id}/command", answers(command)),
                    web.post("/api/entity/{id}/hold", answers(hold)),
                    web.post("/api/entity/{id}/area", answers(place))])
    return app


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    data = Path(os.environ.get("DATA_DIR", "/data"))
    agent = Agent(data)
    runner = web.AppRunner(make_app(agent))
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", 8099))).start()
    async with aiohttp.ClientSession() as session:
        await agent.run(session, os.environ.get("HA_URL", "ws://supervisor/core/websocket"), os.environ["SUPERVISOR_TOKEN"])


if __name__ == "__main__":
    asyncio.run(main())
