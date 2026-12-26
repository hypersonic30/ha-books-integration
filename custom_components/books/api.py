"""Small async clients for Chaptarr and Audiobookshelf, shared by views and the import rescue."""
from __future__ import annotations

import base64
from collections.abc import Callable
from json import loads as json_loads
from pathlib import Path
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_ABS_TOKEN,
    DEFAULT_TOLINO_ACCOUNT,
    CONF_ABS_URL,
    CONF_CHAPTARR_API_KEY,
    CONF_CHAPTARR_URL,
    CONF_KOMGA_API_KEY,
    CONF_KOMGA_URL,
    DEFAULT_AUDIOBOOK_CATEGORY,
    DEFAULT_EBOOK_CATEGORY,
    CONF_NZBGET_PASSWORD,
    CONF_NZBGET_URL,
    CONF_NZBGET_USERNAME,
    CONF_PROWLARR_API_KEY,
    CONF_PROWLARR_URL,
    CONF_TOLINO_TOKEN,
    CONF_TOLINO_URL,
    CONF_VERIFY_SSL,
    DOMAIN,
    REQUEST_TIMEOUT,
    SLOW_REQUEST_TIMEOUT,
)


class UpstreamError(Exception):
    """Raised when Chaptarr/Audiobookshelf answers with an error status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


def get_config(hass: HomeAssistant) -> dict:
    """The live config entry data — updated on reconfigure without a restart."""
    return hass.data.get(DOMAIN, {}).get("config", {})


class _Client:
    def __init__(self, hass: HomeAssistant, base_url: str, headers: dict, verify_ssl: bool) -> None:
        self._hass = hass
        self.base_url = base_url.rstrip("/")
        self.headers = headers
        self._verify_ssl = verify_ssl

    @property
    def session(self) -> aiohttp.ClientSession:
        return async_get_clientsession(self._hass, verify_ssl=self._verify_ssl)

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        data: Any = None,
        params: dict | None = None,
        timeout: float = REQUEST_TIMEOUT,
    ) -> Any:
        async with self.session.request(
            method,
            f"{self.base_url}{path}",
            headers=self.headers,
            json=json,
            data=data,
            params=params,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            body = await resp.read()
            if resp.status >= 400:
                raise UpstreamError(resp.status, body[:500].decode(errors="replace"))
            if not body:
                return None
            text = body.decode(errors="replace")
            if "json" in (resp.content_type or "") or text.lstrip()[:1] in ("{", "["):
                try:
                    return json_loads(text)
                except ValueError:
                    pass
            return text

    async def fetch_bytes(self, path: str, *, max_bytes: int, timeout: float) -> bytes:
        """GET a binary body, refusing anything larger than `max_bytes`."""
        return (await self.fetch_file(path, max_bytes=max_bytes, timeout=timeout))[0]

    async def fetch_file(self, path: str, *, max_bytes: int, timeout: float) -> tuple[bytes, Any]:
        """Like fetch_bytes, but also returns the response headers."""
        async with self.session.get(
            f"{self.base_url}{path}", headers=self.headers, timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            if resp.status >= 400:
                raise UpstreamError(resp.status, (await resp.read())[:500].decode(errors="replace"))
            declared = resp.headers.get("Content-Length", "")
            if declared.isdigit() and int(declared) > max_bytes:
                raise UpstreamError(413, "file too large")
            body = bytearray()
            async for chunk in resp.content.iter_chunked(256 * 1024):
                body += chunk
                if len(body) > max_bytes:
                    raise UpstreamError(413, "file too large")
            return bytes(body), resp.headers

    async def fetch_to(self, path: str, target: Path, *, max_bytes: int, on_bytes: Callable[[int], None] | None = None) -> int:
        """GET a body of any size into a file (never held in memory); returns the number of bytes. No limit on the time it takes as long
        as something arrives."""
        run = self._hass.async_add_executor_job
        async with self.session.get(
            f"{self.base_url}{path}", headers=self.headers, timeout=aiohttp.ClientTimeout(total=None, sock_connect=REQUEST_TIMEOUT, sock_read=120),
        ) as resp:
            if resp.status >= 400:
                raise UpstreamError(resp.status, (await resp.read())[:500].decode(errors="replace"))
            handle, size = await run(target.open, "wb"), 0
            try:
                async for chunk in resp.content.iter_chunked(1024 * 1024):
                    size += len(chunk)
                    if size > max_bytes:
                        raise UpstreamError(413, "file too large")
                    await run(handle.write, chunk)
                    if on_bytes:
                        on_bytes(size)
            finally:
                await run(handle.close)
        return size

    async def get(self, path: str, **kwargs: Any) -> Any:
        return await self.request("GET", path, **kwargs)

    async def post(self, path: str, json: Any = None, **kwargs: Any) -> Any:
        return await self.request("POST", path, json=json, **kwargs)


class ChaptarrClient(_Client):
    """Chaptarr /api/v1 with X-Api-Key auth."""

    def __init__(self, hass: HomeAssistant, cfg: dict) -> None:
        super().__init__(
            hass,
            f"{cfg.get(CONF_CHAPTARR_URL, '').rstrip('/')}/api/v1",
            {"X-Api-Key": cfg.get(CONF_CHAPTARR_API_KEY, "")},
            cfg.get(CONF_VERIFY_SSL, True),
        )

    async def async_download_client_categories(self) -> dict[str, str]:
        """The audiobook/ebook category Chaptarr's own, enabled usenet download client watches (Chaptarr ->
        Settings -> Download Clients), so a fallback grab (chaptarr_fallback.py) lands exactly where Chaptarr's
        completed-download handling already looks. Read live, not configured separately, so it can never drift
        out of sync with Chaptarr's own setting - which is exactly what went wrong with the earlier fixed
        "Chaptarr" default (a hidden, unused legacy field; the real fields are audiobookCategory/ebookCategory)."""
        clients = await self.get("/downloadclient")
        for client in clients or []:
            if client.get("protocol") != "usenet" or not client.get("enable"):
                continue
            fields = {f.get("name"): f.get("value") for f in client.get("fields") or []}
            return {
                "audiobook": str(fields.get("audiobookCategory") or DEFAULT_AUDIOBOOK_CATEGORY),
                "ebook": str(fields.get("ebookCategory") or DEFAULT_EBOOK_CATEGORY),
            }
        return {"audiobook": DEFAULT_AUDIOBOOK_CATEGORY, "ebook": DEFAULT_EBOOK_CATEGORY}


class AbsClient(_Client):
    """Audiobookshelf /api with bearer-token auth."""

    def __init__(self, hass: HomeAssistant, cfg: dict) -> None:
        super().__init__(
            hass,
            f"{cfg.get(CONF_ABS_URL, '').rstrip('/')}/api",
            {"Authorization": f"Bearer {cfg.get(CONF_ABS_TOKEN, '')}"},
            cfg.get(CONF_VERIFY_SSL, True),
        )


class KomgaClient(_Client):
    """Komga /api with an API key (header X-API-Key)."""

    def __init__(self, hass: HomeAssistant, cfg: dict) -> None:
        super().__init__(
            hass,
            f"{(cfg.get(CONF_KOMGA_URL) or '').rstrip('/')}/api",
            {"X-API-Key": cfg.get(CONF_KOMGA_API_KEY) or ""},
            cfg.get(CONF_VERIFY_SSL, True),
        )

    @property
    def configured(self) -> bool:
        return self.base_url != "/api" and bool(self.headers["X-API-Key"])


class TolinoBridgeClient(_Client):
    """tolino-bridge (Tolino Cloud upload service) with bearer-token auth."""

    def __init__(self, hass: HomeAssistant, cfg: dict, account: str | None = None) -> None:
        headers = {"Authorization": f"Bearer {cfg.get(CONF_TOLINO_TOKEN, '')}"}
        if account and account != DEFAULT_TOLINO_ACCOUNT:
            headers["X-Tolino-Account"] = account           # which Thalia account of the bridge (the default one needs no header)
        super().__init__(
            hass,
            (cfg.get(CONF_TOLINO_URL) or "").rstrip("/"),
            headers,
            cfg.get(CONF_VERIFY_SSL, True),
        )

    @property
    def configured(self) -> bool:
        return bool(self.base_url) and self.headers["Authorization"] != "Bearer "


class ProwlarrClient(_Client):
    """Prowlarr /api/v1 with X-Api-Key auth. Used only by the Chaptarr fallback search (chaptarr_fallback.py) to
    query indexers directly when Chaptarr's own search comes back empty - never by the card proxy."""

    def __init__(self, hass: HomeAssistant, cfg: dict) -> None:
        super().__init__(
            hass,
            f"{(cfg.get(CONF_PROWLARR_URL) or '').rstrip('/')}/api/v1",
            {"X-Api-Key": cfg.get(CONF_PROWLARR_API_KEY) or ""},
            cfg.get(CONF_VERIFY_SSL, True),
        )
        self.configured = bool(cfg.get(CONF_PROWLARR_URL)) and bool(cfg.get(CONF_PROWLARR_API_KEY))


class NzbgetClient(_Client):
    """NZBGet's JSON-RPC API (HTTP Basic Auth), for the one call the fallback search needs: handing it an NZB
    directly under Chaptarr's own watched category so Chaptarr's completed-download handling imports it."""

    def __init__(self, hass: HomeAssistant, cfg: dict) -> None:
        user = cfg.get(CONF_NZBGET_USERNAME) or ""
        password = cfg.get(CONF_NZBGET_PASSWORD) or ""
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        super().__init__(
            hass,
            (cfg.get(CONF_NZBGET_URL) or "").rstrip("/"),
            {"Authorization": f"Basic {token}"},
            cfg.get(CONF_VERIFY_SSL, True),
        )
        self.configured = bool(cfg.get(CONF_NZBGET_URL)) and bool(user)

    async def append(self, *, filename: str, content_b64: str, category: str, dupe_key: str) -> int:
        """Adds an NZB (its content, base64-encoded) to NZBGet's queue; returns the new NZBID.

        Positional JSON-RPC params per nzbgetcom/nzbget docs/api/APPEND.md (JSON-RPC takes no named args):
        Filename, Content, Category, Priority, AddToTop, AddPaused, DupeKey, DupeScore, DupeMode, AutoCategory,
        PPParameters. `dupe_key` is set by the caller so NZBGet's own dupe-check is a second line of defense
        against a double-grab if our local state was somehow lost between a grab and its save."""
        body = {"method": "append", "params": [
            filename, content_b64, category, 0, False, False, dupe_key, 0, "SCORE", False, []]}
        resp = await self.post("/jsonrpc", json=body, timeout=SLOW_REQUEST_TIMEOUT)
        result = resp.get("result") if isinstance(resp, dict) else None
        if not isinstance(resp, dict) or resp.get("error") or not isinstance(result, int) or result <= 0:
            raise UpstreamError(200, f"NZBGet append failed: {resp}")
        return result


async def async_bridge_accounts(hass: HomeAssistant, cfg: dict) -> list[str] | None:
    """The Thalia accounts the bridge knows (None: no bridge configured, or it does not answer right now).

    Asks `GET /accounts` (works without a default account); an older bridge has no such route and answers its /status instead
    (its only account is the default one)."""
    bridge = TolinoBridgeClient(hass, cfg)
    if not bridge.configured:
        return None
    names = None
    try:
        body = await bridge.get("/accounts")
        names = body.get("accounts") if isinstance(body, dict) else None
    except UpstreamError as exc:
        if exc.status != 404:
            return None
    except (aiohttp.ClientError, TimeoutError):
        return None
    if names is None:
        try:
            status = await bridge.get("/status")
        except (UpstreamError, aiohttp.ClientError, TimeoutError):
            return None
        names = status.get("accounts") if isinstance(status, dict) else None
    return [str(n) for n in names] if isinstance(names, list) else [DEFAULT_TOLINO_ACCOUNT]
