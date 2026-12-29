"""The AI services the agent may ask: which ones, in what order, and which models they offer."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

# Address checked on 2026-12-28. Each lists its models at <address>/models.
PRESETS = [
    ("Apmix", "https://api.apmix.ai/v1"),
    ("OpenAI", "https://api.openai.com/v1"),
    ("Claude (Anthropic)", "https://api.anthropic.com/v1"),
    ("Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai"),
    ("xAI Grok", "https://api.x.ai/v1"),
    ("Meta AI", "https://api.meta.ai/v1"),
    ("Mistral", "https://api.mistral.ai/v1"),
    ("DeepSeek", "https://api.deepseek.com/v1"),
    ("Qwen (Alibaba)", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
    ("Kimi (Moonshot)", "https://api.moonshot.ai/v1"),
    ("GLM (Z.ai)", "https://api.z.ai/api/paas/v4"),
    ("MiniMax", "https://api.minimax.io/v1"),
    ("Cohere", "https://api.cohere.ai/compatibility/v1"),
    ("Perplexity", "https://api.perplexity.ai/v1"),
    ("OpenRouter", "https://openrouter.ai/api/v1"),
    ("Ollama Cloud", "https://ollama.com/v1"),
    ("Groq", "https://api.groq.com/openai/v1"),
    ("Cerebras", "https://api.cerebras.ai/v1"),
    ("Together AI", "https://api.together.xyz/v1"),
    ("Fireworks AI", "https://api.fireworks.ai/inference/v1"),
    ("NVIDIA", "https://integrate.api.nvidia.com/v1"),
    ("Hugging Face", "https://router.huggingface.co/v1"),
    ("DeepInfra", "https://api.deepinfra.com/v1/openai"),
    ("SambaNova", "https://api.sambanova.ai/v1"),
]
OLLAMA_CATALOGUE = "https://ollama.com/api/tags"
OLLAMA_APP = "76e18fb5-ollama"  # the Ollama app's address inside Home Assistant
LOCAL_PORTS = {11434: "Ollama", 1234: "LM Studio", 8080: "llama.cpp", 8000: "vLLM"}


class ProviderError(RuntimeError):
    """A fault written for the person reading the dashboard. `retry`: it may pass by itself."""

    def __init__(self, message: str, retry: bool = False) -> None:
        super().__init__(message)
        self.retry = retry


def is_local(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return "." not in host or host.endswith((".local", ".lan", ".home", ".local.hass.io"))


def clean_url(url: str) -> str:
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.query or parts.fragment:
        raise ProviderError("Enter a web address that starts with http:// or https://")
    # Local servers are often written without the /v1 that the OpenAI-style interface needs.
    return url + "/v1" if not parts.path and is_local(url) else url


class Providers:
    """An ordered list kept in the app's private folder. The first is the main AI, the rest are backups."""

    def __init__(self, file: Path, session: aiohttp.ClientSession | None = None) -> None:
        self.file, self.session = file, session
        self.status: dict[str, tuple[bool, str]] = {}  # the last answer of each service
        try:
            self.items: list[dict] = json.loads(file.read_text())
        except (OSError, ValueError):
            self.items = []
        for item in self.items:
            item.setdefault("models", [])  # entries from before version 0.4

    def _save(self) -> None:
        temp = self.file.with_suffix(".tmp")
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
            json.dump(self.items, handle)
        temp.replace(self.file)

    def get(self, id_: str) -> dict:
        found = next((p for p in self.items if p["id"] == id_), None)
        if found is None:
            raise ProviderError("That AI service is no longer in the list")
        return found

    def view(self) -> list[dict]:
        """Everything except the keys, which never leave the app again once saved."""
        return [{"id": p["id"], "name": p["name"], "url": p["url"], "model": p["model"], "models": p["models"], "has_key": bool(p["key"]),
                 "local": is_local(p["url"]), "ok": self.status.get(p["id"], (None, ""))[0],
                 "message": self.status.get(p["id"], (None, ""))[1]} for p in self.items]

    def put(self, data: dict) -> dict:
        text = {k: str(data.get(k) or "").strip() for k in ("id", "name", "url", "key")}
        url = clean_url(text["url"])
        if text["id"]:
            item = self.get(text["id"])
            if urlsplit(url)[:2] != urlsplit(item["url"])[:2]:
                item["key"] = item["model"] = ""  # a saved key must not be sent to a different address
                item["models"] = []
        else:
            item = {"id": uuid.uuid4().hex[:8], "key": "", "model": "", "models": []}
            self.items.append(item)
        self.status.pop(item["id"], None)
        item.update(name=text["name"][:60] or urlsplit(url).hostname, url=url)
        if text["key"]:
            item["key"] = text["key"]
        self._save()
        return item

    def remove(self, id_: str) -> None:
        self.items.remove(self.get(id_))
        self.status.pop(id_, None)
        self._save()

    def move_up(self, id_: str) -> None:
        at = self.items.index(self.get(id_))
        if at:
            self.items[at - 1], self.items[at] = self.items[at], self.items[at - 1]
            self._save()

    # Talking to a service

    async def _request(self, method: str, url: str, key: str = "", timeout: float = 15, **kwargs) -> dict | list:
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        if key and urlsplit(url).hostname == "api.anthropic.com":
            headers |= {"x-api-key": key, "anthropic-version": "2023-06-01"}
        try:
            async with self.session.request(method, url, headers=headers, allow_redirects=False,
                                            timeout=aiohttp.ClientTimeout(total=timeout, sock_connect=min(timeout, 8)), **kwargs) as response:
                body = await response.text()
                if response.status != 200:
                    raise ProviderError(explain(response.status, body, key), retry=response.status >= 500)
                return json.loads(body)
        except aiohttp.ConnectionTimeoutError as err:
            raise ProviderError("The service can't be reached. It may be down.", retry=True) from err
        except TimeoutError as err:
            raise ProviderError(f"No answer within {round(timeout)} seconds.", retry=True) from err
        except aiohttp.ClientError as err:
            raise ProviderError("Can't connect to this address.", retry=True) from err
        except ValueError as err:
            raise ProviderError("This address did not answer like an AI service.") from err

    def choose(self, id_: str, model: str) -> None:
        model = str(model or "").strip()[:200]
        if not model:
            raise ProviderError("Choose a model first.")
        self.get(id_)["model"] = model
        self.status.pop(id_, None)
        self._save()

    async def connect(self, id_: str) -> None:
        """Test the address and key by asking for the models, and keep the list for the drop-down."""
        item = self.get(id_)
        try:
            item["models"] = await self.models(id_)
        except ProviderError as err:
            self.status[id_] = (False, str(err))
            raise
        self._save()

    async def models(self, id_: str) -> list[dict]:
        """Models in groups: running, installed, cloud, or simply all of them."""
        item = self.get(id_)
        if is_local(item["url"]) and (ollama := await self._ollama_models(item)):
            return ollama
        if not item["key"] and not is_local(item["url"]) and urlsplit(item["url"]).hostname != "ollama.com":
            raise ProviderError("Enter the key, then test again.")
        data = await self._request("GET", item["url"] + "/models", item["key"])
        rows = data.get("data", []) if isinstance(data, dict) else data
        names = sorted({str(r["id"]) for r in rows if isinstance(r, dict) and r.get("id")}, key=str.lower)
        if not names:
            raise ProviderError("This service offers no models.")
        return [{"group": "Models", "models": names}]

    async def _ollama_models(self, item: dict) -> list[dict] | None:
        root = item["url"].removesuffix("/v1")
        try:
            tags = (await self._request("GET", root + "/api/tags", item["key"], 5))["models"]
        except (ProviderError, KeyError, TypeError):
            return None  # another kind of local server
        running, catalogue = await asyncio.gather(self._request("GET", root + "/api/ps", item["key"], 5),
                                                  self._request("GET", OLLAMA_CATALOGUE), return_exceptions=True)
        active = {m["name"] for m in running["models"] or []} if isinstance(running, dict) else set()
        local = sorted(m["name"] for m in tags or [] if not m.get("remote_host"))
        cloud = {m["name"] for m in tags or [] if m.get("remote_host")}
        known = {m.get("remote_model") for m in tags or []}
        if isinstance(catalogue, dict):
            cloud |= {n + ("-cloud" if ":" in n else ":cloud")
                      for n in (m["name"] for m in catalogue.get("models", [])) if n not in known}
        groups = [("Running now on this server", [n for n in local if n in active]),
                  ("Installed on this server", [n for n in local if n not in active]),
                  ("Ollama Cloud, needs an Ollama plan or credit", sorted(cloud, key=str.lower))]
        return [{"group": g, "models": m} for g, m in groups if m]

    async def chat(self, item: dict, messages: list[dict]) -> str:
        try:
            # Without a graphics card a local model can need several minutes.
            data = await self._request("POST", item["url"] + "/chat/completions", item["key"],
                                       600 if is_local(item["url"]) else 90,
                                       json={"model": item["model"], "messages": messages})
            try:
                text = data["choices"][0]["message"]["content"] or ""
            except (KeyError, IndexError, TypeError) as err:
                raise ProviderError("The answer had no text in it.") from err
        except ProviderError as err:
            self.status[item["id"]] = (False, str(err))
            raise
        self.status[item["id"]] = (True, "")
        return text

    async def prepare(self, item: dict) -> None:
        """Ollama must know a cloud model before it can pass requests on. This fetches a few hundred bytes."""
        if is_local(item["url"]) and item["model"].endswith(("-cloud", ":cloud")):
            root = item["url"].removesuffix("/v1")
            await self._request("POST", root + "/api/pull", item["key"], 60, json={"model": item["model"], "stream": False})

    async def test(self, id_: str) -> str:
        item = self.get(id_)
        if not item["model"]:
            raise ProviderError("Choose a model first.")
        started = time.monotonic()
        try:
            await self.prepare(item)
        except ProviderError as err:
            self.status[id_] = (False, str(err))
            raise
        await self.chat(item, [{"role": "user", "content": "Answer with the single word: ready"}])
        return f"Works. It answered in {time.monotonic() - started:.1f} seconds."

    # Finding servers at home

    async def _probe(self, host: str, port: int) -> dict | None:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 1)
            writer.close()
        except (OSError, TimeoutError):
            return None
        root = f"http://{host}:{port}"
        try:
            if port == 11434:
                await self._request("GET", root + "/api/version", timeout=4)
            elif "data" not in await self._request("GET", root + "/v1/models", timeout=4):
                return None
        except (ProviderError, TypeError):
            return None
        where = "on this Home Assistant" if host == OLLAMA_APP else f"at {host}"
        return {"name": f"{LOCAL_PORTS[port]} {where}", "url": root + "/v1"}

    async def discover(self, addresses: list[str], own: set[str] = frozenset()) -> list[dict]:
        """Look for AI servers: always the Ollama app, and the home network for the addresses given.

        `addresses` are networks to search, such as 192.168.1.5/24. `own` are all addresses of this machine.
        """
        limit = asyncio.Semaphore(100)

        async def probe(host: str, port: int) -> dict | None:
            async with limit:
                return await self._probe(host, port)

        hosts: set[str] = set()
        for address in addresses:
            network = ipaddress.ip_network(address, strict=False)
            if network.version == 4 and network.is_private and network.prefixlen >= 24:
                hosts |= {str(h) for h in network.hosts()}
        targets = [(OLLAMA_APP, 11434)] + [(h, p) for h in sorted(hosts) for p in LOCAL_PORTS]
        found = [f for f in await asyncio.gather(*(probe(h, p) for h, p in targets)) if f]
        app = any(OLLAMA_APP in f["url"] for f in found)
        known = {p["url"] for p in self.items}
        # The Ollama app also answers on this machine's own network address.
        return [f for f in found if f["url"] not in known
                and not (app and urlsplit(f["url"]).hostname in own and urlsplit(f["url"]).port == 11434)]


def explain(status: int, body: str, key: str) -> str:
    if status in (401, 403):
        return "The key was refused." if key else "This service needs a key."
    if status == 402:
        return "This account needs credit or a plan."
    if status == 429:
        return "Too many requests or no credit left on this account."
    try:
        detail = json.loads(body)["error"]
        detail = detail["message"] if isinstance(detail, dict) else detail
    except (ValueError, KeyError, TypeError):
        detail = ""
    detail = str(detail)[:200]
    if key:
        detail = detail.replace(key, "…")
    return f"The service answered with error {status}" + (f": {detail}" if detail else "")
