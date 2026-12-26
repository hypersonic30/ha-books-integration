"""New books by the authors of this library: what came out lately, what is announced, and a push on the day a book appears.

Source is Chaptarr's calendar. Chaptarr keeps the whole catalogue of every author it knows, with release dates, whether or not anybody asked
for those books. Only authors with at least one book in the library count (Audiobookshelf, so books that came from tolino or by hand too) -
an author that merely slipped in with a wrong search does not.

People switch the push on for themselves (`notify_releases`). Nobody is flooded: what was already out when the switch was turned on is
taken as known, each book is reported once, all of a day in one message, and never at night. People with Kinderschutz get neither the list
nor the push, because it names books nobody has released for them."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import date, timedelta

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import AbsClient, ChaptarrClient, UpstreamError, get_config
from .const import (
    CONF_NOTIFY_RELEASES,
    CONF_NOTIFY_SERVICE,
    CONF_RESTRICT_BOOKS,
    RELEASES_AHEAD_DAYS,
    RELEASES_BACK_DAYS,
    RELEASES_CACHE_SECONDS,
    RELEASES_PUSH_HOURS,
    RELEASES_PUSH_WINDOW_DAYS,
    SLOW_REQUEST_TIMEOUT,
)
from .notify_helper import async_push
from .users import get_users
from .wishes import _norm

_LOGGER = logging.getLogger(__name__)
STORAGE_KEY = "books_releases"
MAX_NAMED = 5                      # titles spelled out in one push, the rest is a number

_NOISE = re.compile(r"\s*[(\[](?:german|deutsche|kindle|english)\s*(?:edition|ausgabe)[)\]]", re.I)


def short_title(title: str) -> str:
    """Shop titles carry advertising ("Empire falls: Roman | Weltraumabenteuer über … (German Edition)"). Keep the title."""
    text = _NOISE.sub("", title or "").split(" | ")[0]
    text = re.sub(r":\s*(?:Ein\s+)?(?:Roman|Thriller|Krimi)\b.*$", "", text)
    text = re.sub(r"\s+-\s*$", "", text).strip()
    return text or (title or "").strip()


def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])           # only the date counts; Chaptarr always says midnight UTC
    except ValueError:
        return None


def build_releases(calendar: list[dict], authors: list[dict], today: date, shelf: dict[str, set[str]] | None = None) -> list[dict]:
    """One entry per title (ebook and audiobook together), newest announcement last. `shelf`: the library's authors with their titles."""
    shelf = shelf or {}
    names = {a.get("id"): a.get("authorName") or "" for a in authors
             if ((a.get("statistics") or {}).get("bookFileCount") or 0) > 0 or _norm(a.get("authorName") or "") in shelf}
    found: dict[tuple, dict] = {}
    for book in calendar:
        day = _day(book.get("releaseDate"))
        if day is None or book.get("authorId") not in names or not book.get("foreignBookId"):
            continue
        title = short_title(book.get("title") or "")
        key = (book["authorId"], title.casefold())
        stats = book.get("statistics") or {}
        have = bool(book.get("hasFiles") or stats.get("bookFileCount")
                    or _norm(title) in shelf.get(_norm(names[book["authorId"]]), ()))
        # The shop's address first, like the card does for search results; Chaptarr's own copy otherwise.
        image = next((i for i in book.get("images") or [] if i.get("coverType") == "cover"), {})
        cover = image.get("remoteUrl") or image.get("url") or ""
        kind = "audiobook" if book.get("mediaType") == "audiobook" else "ebook"
        entry = found.get(key)
        if entry is None:
            found[key] = {"key": str(book["foreignBookId"]), "title": title, "author": names[book["authorId"]],
                          "series": book.get("seriesTitle") or "", "date": day.isoformat(), "released": day <= today,
                          "media_types": [kind], "have": have, "wanted": bool(book.get("monitored")), "cover": cover}
            continue
        if kind not in entry["media_types"]:
            entry["media_types"] = sorted([*entry["media_types"], kind])
        entry["have"] = entry["have"] or have
        entry["wanted"] = entry["wanted"] or bool(book.get("monitored"))
        entry["cover"] = entry["cover"] or cover
        if day.isoformat() < entry["date"]:                 # the first of the two decides when it is out
            entry.update(date=day.isoformat(), released=day <= today, key=str(book["foreignBookId"]))
    return sorted(found.values(), key=lambda e: (e["date"], e["title"]))


class Releases:
    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store: Store = Store(hass, 1, STORAGE_KEY)
        self._known: dict[str, list[str]] = {}               # person -> books already reported (or out before the switch)
        self._raw: tuple[list, list] | None = None
        self._shelf: dict[str, set[str]] = {}
        self._read_at = 0.0
        self._lock = asyncio.Lock()

    async def async_load(self) -> None:
        self._known = dict((await self._store.async_load() or {}).get("known", {}))

    async def async_list(self) -> list[dict]:
        """The current list. Chaptarr is asked at most every few hours; if it is down, the last answer still counts."""
        async with self._lock:                               # two people opening the card at once ask Chaptarr once
            if self._raw is None or time.monotonic() - self._read_at > RELEASES_CACHE_SECONDS:
                try:
                    self._raw = await self._read()
                    self._read_at = time.monotonic()
                except (UpstreamError, aiohttp.ClientError, TimeoutError) as exc:
                    if self._raw is None:
                        raise
                    _LOGGER.debug("books: Chaptarr's calendar cannot be read, using the last answer: %s", exc)
        calendar, authors = self._raw
        return build_releases(calendar, authors, dt_util.now().date(), self._shelf)

    async def _read(self) -> tuple[list, list]:
        client = ChaptarrClient(self._hass, get_config(self._hass))
        today = dt_util.now().date()
        calendar = await client.get("/calendar", params={
            "start": (today - timedelta(days=RELEASES_BACK_DAYS)).isoformat(),
            "end": (today + timedelta(days=RELEASES_AHEAD_DAYS)).isoformat(),
            "unmonitored": "true"}, timeout=SLOW_REQUEST_TIMEOUT)
        authors = await client.get("/author", timeout=SLOW_REQUEST_TIMEOUT)
        try:
            self._shelf = await self._read_shelf()
        except (UpstreamError, aiohttp.ClientError, TimeoutError) as exc:
            _LOGGER.debug("books: Audiobookshelf cannot be read, new books use the last known library: %s", exc)
        return list(calendar or []), list(authors or [])

    async def _read_shelf(self) -> dict[str, set[str]]:
        client = AbsClient(self._hass, get_config(self._hass))
        shelf: dict[str, set[str]] = {}
        for library in (await client.get("/libraries") or {}).get("libraries", []):
            if library.get("mediaType") != "book":
                continue
            data = await client.get(f"/libraries/{library['id']}/items", params={"limit": 0, "minified": 1}, timeout=SLOW_REQUEST_TIMEOUT)
            for item in (data or {}).get("results", []):
                meta = (item.get("media") or {}).get("metadata") or {}
                for author in (meta.get("authorName") or "").split(","):
                    if _norm(author):
                        shelf.setdefault(_norm(author), set()).add(_norm(short_title(meta.get("title") or "")))
        return shelf

    # -- the push -------------------------------------------------------

    async def async_tick(self, _now=None) -> None:
        try:
            await self._check()
        except (UpstreamError, aiohttp.ClientError, TimeoutError) as exc:
            _LOGGER.debug("books: new releases not checked, Chaptarr does not answer: %s", exc)
        except Exception:  # noqa: BLE001 - a background job must never take anything down
            _LOGGER.exception("books: checking new releases failed")

    async def _check(self) -> None:
        people = {uid: p for uid, p in get_users(self._hass).items()
                  if p.get(CONF_NOTIFY_RELEASES) and p.get(CONF_NOTIFY_SERVICE) and not p.get(CONF_RESTRICT_BOOKS)}
        gone = set(self._known) - set(people)
        for uid in gone:                                     # switched off: switching it on again starts afresh
            del self._known[uid]
        if gone:
            await self._save()
        if not people:
            return
        now = dt_util.now()
        oldest = (now.date() - timedelta(days=RELEASES_PUSH_WINDOW_DAYS)).isoformat()
        out = [r for r in await self.async_list() if r["released"] and r["date"] >= oldest]
        for uid, person in people.items():
            if uid not in self._known:
                self._known[uid] = [r["key"] for r in out]
                await self._save()
                continue
            new = [r for r in out if r["key"] not in self._known[uid]]
            if not new or not RELEASES_PUSH_HOURS[0] <= now.hour < RELEASES_PUSH_HOURS[1]:
                continue
            # Remember first: a push that fails half-way must not come again every hour.
            self._known[uid] = [r["key"] for r in out]
            await self._save()
            tell = [r for r in new if not r["have"] and not r["wanted"]]      # asked for already: "your book is there" follows
            if tell:
                await async_push(self._hass, "Neu erschienen", _message(tell), targets=person[CONF_NOTIFY_SERVICE])

    async def _save(self) -> None:
        await self._store.async_save({"known": self._known})


def _message(books: list[dict]) -> str:
    lines = [f"„{b['title']}“ von {b['author']}" for b in books[:MAX_NAMED]]
    if len(books) > MAX_NAMED:
        lines.append(f"und {len(books) - MAX_NAMED} weitere")
    return "\n".join(lines)
