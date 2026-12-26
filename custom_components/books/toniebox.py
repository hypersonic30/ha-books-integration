"""Put an audiobook from Audiobookshelf on a figure of the Toniebox.

The work with teddyCloud (figures, converting, assigning) is done by the TeddyCloud integration in the same Home Assistant, reached through
`hass.data["teddycloud"]["_tag_audio"]`; without it the feature is off. This module fetches the book, plans its chapters and runs the jobs:
one after the other (teddyCloud converts about 20 times faster than playing), kept across a restart, with a push at the end."""
from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
import re
import shutil
import time
import uuid

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .api import AbsClient, UpstreamError
from .const import CONF_NOTIFY_SERVICE, DOMAIN
from .notify_helper import async_push
from .users import access_denied, config_for, person_of

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = "books_toniebox"
TMP_DIR = ".books_toniebox_tmp"
MAX_CHAPTERS = 99                       # what a TAF of teddyCloud can hold
MAX_SECONDS = 45 * 3600                 # teddyCloud's limit is a file of 2 GB, about 48 hours
MAX_WAITING = 20
SAME_PLACE_S = 1.5                      # a chapter that starts this close to the start of a file starts with that file
MIN_CHAPTER_S = 1.0
SPARE_BYTES = 300_000_000               # what has to stay free on Home Assistant's disk
PUSH_AFTER_S = 60                       # quicker than this: whoever started it is still looking at the card
WAITING, RUNNING, FAILED = "waiting", "running", "failed"
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f\[\]]')


class TonieError(Exception):
    """`code` is machine-readable (the card has the texts), `status` the HTTP status."""

    def __init__(self, code: str, message: str = "", status: int = 409) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status = code, message or code, status


def studio(hass: HomeAssistant):
    """The TeddyCloud integration's side of this, or None (not installed, too old, or no server set up)."""
    found = hass.data.get("teddycloud", {}).get("_tag_audio")
    return found if found is not None and getattr(found, "api_version", 0) == 1 and found.servers else None


def plan_chapters(files: list[dict], chapters: list[dict]) -> tuple[list[float], list[str], bool]:
    """(start of every chapter in seconds, their titles, "each file is one chapter").

    More than 99 chapters: the two neighbours that are shortest together become one, until it fits."""
    file_starts, total = [], 0.0
    for f in files:
        file_starts.append(total)
        total += float(f.get("duration") or 0)
    marks: list[tuple[float, str]] = []
    for c in sorted(chapters, key=lambda c: float(c.get("start") or 0)):
        start = max(0.0, float(c.get("start") or 0))
        if start < total - MIN_CHAPTER_S and (not marks or start - marks[-1][0] >= MIN_CHAPTER_S):
            marks.append((start, str(c.get("title") or "").strip()))
    if len(marks) < 2 and len(files) > 1:                        # no chapters worth the name: the files are the chapters
        marks = [(s, "") for s in file_starts]
    if not marks or marks[0][0] >= MIN_CHAPTER_S:
        marks.insert(0, (0.0, ""))
    marks[0] = (0.0, marks[0][1])
    while len(marks) > MAX_CHAPTERS:
        ends = [m[0] for m in marks[1:]] + [total]
        i = min(range(len(marks) - 1), key=lambda i: ends[i + 1] - marks[i][0])
        del marks[i + 1]
    whole = len(marks) == len(files) and all(abs(m[0] - s) < SAME_PLACE_S for m, s in zip(marks, file_starts))
    return [m[0] for m in marks], [m[1] or f"Kapitel {i + 1}" for i, m in enumerate(marks)], whole


def describe_book(item: dict) -> dict:
    """What a job needs to know about an Audiobookshelf item. Raises TonieError for one that cannot go on a figure."""
    media = item.get("media") or {}
    files = sorted((f for f in media.get("audioFiles") or [] if not f.get("exclude") and not f.get("invalid") and f.get("ino")),
                   key=lambda f: f.get("index") or 0)
    if not files:
        raise TonieError("no_audio", "This item has no audio files", 422)
    seconds = sum(float(f.get("duration") or 0) for f in files)
    if not 0 < seconds <= MAX_SECONDS:
        raise TonieError("too_long", "The audiobook is too long for one figure", 422)
    meta = media.get("metadata") or {}
    starts, titles, whole = plan_chapters(files, media.get("chapters") or [])
    size = sum(int((f.get("metadata") or {}).get("size") or 0) for f in files)
    title = str(meta.get("title") or "Hörbuch").strip()
    # The name carries what the result depends on: a book that was replaced in Audiobookshelf is converted anew.
    key = hashlib.sha1(repr((item.get("id"), size, round(seconds, 1), [round(s, 1) for s in starts], [f["ino"] for f in files])).encode()).hexdigest()[:10]
    return {"title": title, "author": str(meta.get("authorName") or "").strip(), "files": files, "size": size, "seconds": seconds,
            "starts": starts, "titles": titles, "whole": whole, "chapters": len(media.get("chapters") or []) or len(files),
            "key": key, "name": f"{' '.join(_UNSAFE.sub(' ', title).split())[:70].strip()} [{key}]"}


def _suffix(audio: dict) -> str:
    ext = str((audio.get("metadata") or {}).get("ext") or "").lower()
    return ext if re.fullmatch(r"\.[a-z0-9]{1,5}", ext) else ".mp3"


class TonieJobs:
    """hass.data["books"]["toniebox"]."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store: Store = Store(hass, 1, STORAGE_KEY)
        self.jobs: list[dict] = []
        self.links: dict[str, dict] = {}            # "server:ruid" -> {item_id, title}: which figure plays which book
        self._progress: dict = {}                   # of the running job: {step, done, total, chapter, since}
        self._worker: asyncio.Task | None = None

    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        self.jobs, self.links = stored.get("jobs") or [], stored.get("links") or {}
        for job in self.jobs:
            if job["state"] == RUNNING:             # Home Assistant was restarted: begin again (what teddyCloud has finished is reused)
                job["state"] = WAITING
        await self._hass.async_add_executor_job(shutil.rmtree, self._tmp, True)
        async_at_started(self._hass, self._at_started)

    @property
    def _tmp(self) -> Path:
        return Path(self._hass.config.path(TMP_DIR))

    async def _at_started(self, hass: HomeAssistant) -> None:
        self._wake()                                # not before: the TeddyCloud integration has to be there

    async def _save(self) -> None:
        await self._store.async_save({"jobs": self.jobs, "links": self.links})

    # ---- for the card ------------------------------------------------------------------------------------------------------------

    def status(self, item_id: str) -> dict:
        """The jobs of one book and the figures it is on. Asks nobody, so it is cheap to call every few seconds."""
        return {"jobs": [self._public(j) for j in self.jobs if j["item_id"] == item_id],
                "figures": [{"id": key, "name": link["figure"]} for key, link in self.links.items() if link["item_id"] == item_id]}

    def _public(self, job: dict) -> dict:
        out = {k: job[k] for k in ("id", "state", "figure", "figure_name", "code", "replaced") if k in job}
        if job["state"] == RUNNING:
            out |= {k: self._progress[k] for k in ("step", "chapter", "chapters", "percent", "left_s") if k in self._progress}
        elif job["state"] == WAITING:
            out["ahead"] = sum(1 for j in self.jobs[:self.jobs.index(job)] if j["state"] != FAILED)
        return out

    async def async_figures(self) -> list[dict]:
        figures = await self._ask(studio(self._hass).async_figures())
        busy = {j["figure"] for j in self.jobs if j["state"] != FAILED}
        out, stale = [], []
        for f in figures:
            key = f"{f['server']}:{f['ruid']}"
            link = self.links.get(key)
            if link and (link["source"] != f["source"] or not f["playable"]):      # changed, released or deleted in teddyCloud itself
                stale.append(key)
                link = None
            out.append({"id": key, "kind": f["kind"], "name": f["name"], "short": f["short"], "picture": f["picture"], "last": f["last"],
                        "content": link["title"] if link else f["content"], "item_id": link["item_id"] if link else None,
                        "own": f["own"], "original_safe": f["original_safe"], "busy": key in busy})
        if stale:
            for key in stale:
                self.links.pop(key, None)
            await self._save()
        return out

    async def async_start(self, user_id: str, item_id: str, figure: str, accept_loss: bool = False) -> dict:
        """Queue one book for one figure. Everything that can be checked is checked now, while somebody is looking."""
        if not _ID.match(item_id):
            raise TonieError("bad_request", "item_id is required", 400)
        if sum(1 for j in self.jobs if j["state"] != FAILED) >= MAX_WAITING:
            raise TonieError("busy", "Too many audiobooks are waiting")
        known = await self._figure(figure)
        if known["busy"]:
            raise TonieError("busy", "Another audiobook is on its way to this figure")
        if known["kind"] == "original" and known["original_safe"] is False and not accept_loss:
            raise TonieError("original_unsafe", "teddyCloud has no copy of the original content")
        book = describe_book(await self._item(user_id, item_id))
        job = {"id": uuid.uuid4().hex[:12], "item_id": item_id, "title": book["title"], "figure": figure, "figure_name": _label(known),
               "replaced": known["content"], "user": user_id, "state": WAITING}
        self.jobs = [j for j in self.jobs if not (j["state"] == FAILED and (j["figure"] == figure or j["item_id"] == item_id))] + [job]
        await self._save()
        self._wake()
        return self._public(job)

    async def async_dismiss(self, job_id: str) -> None:
        """Forget a failed job, or one that has not begun. A running one cannot be stopped (teddyCloud has no way to)."""
        job = next((j for j in self.jobs if j["id"] == job_id), None)
        if job is None:
            return
        if job["state"] == RUNNING:
            raise TonieError("running", "This audiobook is being converted right now")
        self.jobs.remove(job)
        await self._save()

    async def async_release(self, figure: str) -> None:
        """The figure plays again what it played before the audiobook."""
        known = await self._figure(figure)
        if known["busy"]:
            raise TonieError("busy", "An audiobook is on its way to this figure")
        if known["own"]:
            await self._ask(studio(self._hass).async_release(*figure.split(":", 1)))
        if self.links.pop(figure, None) is not None:
            await self._save()

    async def async_name(self, figure: str, name: str) -> None:
        await self._figure(figure)
        await self._ask(studio(self._hass).async_set_name(figure.split(":", 1)[1], name))
        if figure in self.links and name.strip():
            self.links[figure]["figure"] = _label({"name": name.strip()})
            await self._save()

    async def _figure(self, figure: str) -> dict:
        found = next((f for f in await self.async_figures() if f["id"] == figure), None)
        if found is None:
            raise TonieError("unknown_figure", "teddyCloud does not know this figure", 404)
        return found

    async def _ask(self, call):
        """A call of the TeddyCloud integration, with its errors (TagAudioError: code, message) as ours."""
        try:
            return await call
        except Exception as exc:
            code = getattr(exc, "code", None)
            if not isinstance(code, str):
                raise
            raise TonieError(code, getattr(exc, "message", ""), 503 if code == "unreachable" else 502) from exc

    async def _item(self, user_id: str, item_id: str) -> dict:
        """With the person's own token: nobody gets a book on a figure that they cannot see."""
        try:
            return await AbsClient(self._hass, config_for(self._hass, user_id)).get(f"/items/{item_id}", params={"expanded": "1"}) or {}
        except UpstreamError as exc:
            raise TonieError("no_audio" if exc.status in (403, 404) else "abs_error", f"Audiobookshelf: HTTP {exc.status}",
                             404 if exc.status in (403, 404) else 502) from exc
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise TonieError("abs_error", f"Cannot reach Audiobookshelf: {exc}", 502) from exc

    # ---- the work ----------------------------------------------------------------------------------------------------------------

    def _wake(self) -> None:
        if (self._worker is None or self._worker.done()) and any(j["state"] == WAITING for j in self.jobs):
            self._worker = self._hass.async_create_background_task(self._work(), "books_toniebox")

    async def _work(self) -> None:
        while (job := next((j for j in self.jobs if j["state"] == WAITING), None)) is not None:
            job["state"], began, self._progress = RUNNING, time.monotonic(), {}
            await self._save()
            try:
                await self._run(job)
                self.jobs.remove(job)
            except TonieError as exc:
                _LOGGER.warning("books: '%s' did not get on the figure: %s", job["title"], exc)
                job["state"], job["code"] = FAILED, exc.code
            except Exception:  # noqa: BLE001 - the other waiting books must go on
                _LOGGER.exception("books: '%s' did not get on the figure", job["title"])
                job["state"], job["code"] = FAILED, "internal"
            await self._save()
            if time.monotonic() - began >= PUSH_AFTER_S:
                await self._tell(job)

    async def _tell(self, job: dict) -> None:
        targets = (person_of(self._hass, job["user"]) or {}).get(CONF_NOTIFY_SERVICE)
        if not targets:
            return
        if job["state"] == FAILED:
            await async_push(self._hass, "Toniebox", f"„{job['title']}“ hat nicht geklappt ({job['figure_name']}). Einzelheiten stehen beim Buch.", targets=targets)
        else:
            await async_push(self._hass, "Toniebox", f"„{job['title']}“ ist fertig: {job['figure_name']}.", targets=targets)

    async def _run(self, job: dict) -> None:
        box = studio(self._hass)
        if box is None:
            raise TonieError("unreachable", "The TeddyCloud integration is not loaded", 503)
        if access_denied(self._hass, job["user"]):                  # removed since then
            raise TonieError("no_person", "The person who started this is gone", 403)
        server, ruid = job["figure"].split(":", 1)
        abs_client = AbsClient(self._hass, config_for(self._hass, job["user"]))
        self._set("fetch", 0)
        book = describe_book(await self._item(job["user"], job["item_id"]))

        def progress(step: str, done: float) -> None:
            if step == "encode":
                chapter = sum(1 for s in book["starts"] if s <= done) or 1
                self._set("convert", done / book["seconds"], chapter=chapter, chapters=len(book["starts"]))
            else:
                self._set("upload", done / len(book["starts"]))

        taf = await self._ask(box.async_resume(server, book["name"], progress))
        if taf is None:
            work = self._tmp / job["id"]
            try:
                parts = await self._fetch(abs_client, box, job["item_id"], book, work)
                taf = await self._ask(box.async_convert(server, book["name"], parts, progress))
            finally:
                await self._hass.async_add_executor_job(shutil.rmtree, work, True)
        self._set("assign", 0)
        try:
            cover = await abs_client.fetch_bytes(f"/items/{job['item_id']}/cover?format=jpeg&width=400", max_bytes=5_000_000, timeout=30)
        except (UpstreamError, aiohttp.ClientError, TimeoutError):
            cover = None
        await box.async_describe(server, taf, book["key"], book["title"], book["author"], book["titles"], cover)     # also after a restart
        source = await self._ask(box.async_assign(server, ruid, book["name"]))
        self.links[job["figure"]] = {"item_id": job["item_id"], "title": book["title"], "figure": job["figure_name"], "source": source}
        _LOGGER.info("books: '%s' is on the figure %s", book["title"], job["figure_name"])

    def _set(self, step: str, share: float, **extra) -> None:
        """Converting takes nearly all of the time, so it gets nearly all of the bar."""
        low, high = {"fetch": (0, 8), "upload": (8, 14), "convert": (14, 99), "assign": (99, 100)}[step]
        now, share = time.monotonic(), min(1.0, max(0.0, share))
        if self._progress.get("step") != step:
            self._progress = {"step": step, "since": now}
        self._progress |= {"percent": round(low + (high - low) * share), **extra}
        spent = now - self._progress["since"]
        if step == "convert" and share > 0.02 and spent > 5:
            self._progress["left_s"] = round(spent / share * (1 - share))

    async def _fetch(self, abs_client: AbsClient, box, item_id: str, book: dict, work: Path) -> list[Path]:
        """Get the book into `work`, as one file per chapter."""
        run = self._hass.async_add_executor_job
        await run(shutil.rmtree, work, True)
        source, parts = work / "source", work / "parts"
        await run(lambda: [p.mkdir(parents=True) for p in (source, parts)])
        free = (await run(shutil.disk_usage, work)).free
        if free < book["size"] * (1 if book["whole"] else 2) + SPARE_BYTES:
            raise TonieError("no_space", "Not enough free space on Home Assistant's disk", 507)
        files, before = [], 0
        try:
            for i, audio in enumerate(book["files"]):
                path = source / f"{i + 1:03d}{_suffix(audio)}"
                size = int((audio.get("metadata") or {}).get("size") or 0)
                got = await abs_client.fetch_to(f"/items/{item_id}/file/{audio['ino']}", path, max_bytes=book["size"] - before + 1_000_000,
                                                on_bytes=lambda n, b=before: self._set("fetch", (b + n) / max(1, book["size"])))
                if size and got != size:
                    raise TonieError("abs_error", "Audiobookshelf sent an incomplete file", 502)
                before += got
                files.append(path)
        except UpstreamError as exc:
            raise TonieError("abs_error", f"Audiobookshelf: HTTP {exc.status}", 502) from exc
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise TonieError("abs_error", f"Cannot reach Audiobookshelf: {exc}", 502) from exc
        if book["whole"]:
            return files
        cut = await self._ask(box.async_split(files, book["starts"], parts))
        await run(shutil.rmtree, source, True)
        return cut


def _label(figure: dict) -> str:
    return f"„{figure['name']}“" if figure["name"] else f"Figur …{figure['short']}"
