"""Home Assistant WebSocket client."""

from __future__ import annotations

import asyncio
import itertools
import logging

import aiohttp

log = logging.getLogger("agent.ha")


class HAError(RuntimeError):
    pass


class HomeAssistant:
    def __init__(self, session: aiohttp.ClientSession, url: str, token: str) -> None:
        self.session, self.url, self.token = session, url, token
        self._ids = itertools.count(1)
        self._waiting: dict[int, asyncio.Future] = {}
        self._ws: aiohttp.ClientWebSocketResponse | None = None

    async def connect(self) -> None:
        self._ws = await self.session.ws_connect(self.url, heartbeat=30, max_msg_size=0)
        await self._ws.receive_json(timeout=30)
        await self._ws.send_json({"type": "auth", "access_token": self.token})
        answer = await self._ws.receive_json(timeout=30)
        if answer.get("type") != "auth_ok":
            raise HAError("Home Assistant refused the sign-in")

    async def listen(self, on_event) -> None:
        """Runs until the connection closes."""
        try:
            async for message in self._ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    break
                data = message.json()
                if data["type"] == "event":
                    on_event(data["event"])
                elif (future := self._waiting.pop(data.get("id"), None)) and not future.done():
                    if data.get("success", True):
                        future.set_result(data.get("result"))
                    else:
                        future.set_exception(HAError(data.get("error", {}).get("message", "unknown error")))
        finally:
            for future in self._waiting.values():
                if not future.done():
                    future.set_exception(HAError("connection lost"))
            self._waiting.clear()

    async def send(self, type_: str, timeout: float = 30, **fields):
        if self._ws is None or self._ws.closed:
            raise HAError("not connected")
        id_ = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        self._waiting[id_] = future
        try:
            await self._ws.send_json({"id": id_, "type": type_, **fields})
            return await asyncio.wait_for(future, timeout)
        finally:
            self._waiting.pop(id_, None)

    async def call(self, domain: str, service: str, data: dict, entity_id: str | None = None,
                   response: bool = False, timeout: float = 30) -> dict:
        fields: dict = {"domain": domain, "service": service, "service_data": data}
        if entity_id:
            fields["target"] = {"entity_id": entity_id}
        if response:
            fields["return_response"] = True
        return await self.send("call_service", timeout=timeout, **fields)
