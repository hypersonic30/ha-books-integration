"""New books by the library's authors: the list for the card and the push on the day a book comes out."""
from datetime import date

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.books.const import DOMAIN, RELEASES_CACHE_SECONDS
from custom_components.books.releases import build_releases, short_title
from .conftest import ABS, CHAPTARR, ENTRY_DATA, admin_person

JSON = {"Content-Type": "application/json"}
TODAY = date(2026, 12, 26)
AUTHORS = [{"id": 8, "authorName": "Andreas Suchanek", "statistics": {"bookFileCount": 2}},
           {"id": 9, "authorName": "Tsugumi Ohba", "statistics": {"bookFileCount": 0}}]


def book(ref, title, day, author=8, media="ebook", **kw):
    """Shaped like a record of Chaptarr's GET /api/v1/calendar."""
    return {"foreignBookId": ref, "title": title, "releaseDate": f"{day}T00:00:00Z", "authorId": author, "mediaType": media,
            "monitored": False, "hasFiles": False, "statistics": {"bookFileCount": 0}, "seriesTitle": "",
            "images": [{"coverType": "cover", "url": f"/MediaCover/Books/{ref}/cover.jpg?v=1"}], **kw}


@pytest.mark.parametrize("raw, title", [
    ("Empire falls: Roman | Weltraumabenteuer über ein Artefakt (German Edition)", "Empire falls"),
    ("Quit playing games: Roman - Golden Boy meets Confident Girl: Band 2", "Quit playing games"),
    ("Ewigsturm (Die Klinge der Hexe 4)", "Ewigsturm (Die Klinge der Hexe 4)"),
    ("Heliosphere 2265: Der KI-Zyklus 1 - Hinter dem Tachyonenschleier", "Heliosphere 2265: Der KI-Zyklus 1 - Hinter dem Tachyonenschleier"),
    ("Loving: Romance forever", "Loving: Romance forever"),
    ("(German Edition)", "(German Edition)"),
])
def test_short_title(raw, title):
    assert short_title(raw) == title


def test_list_merges_kinds_sorts_and_ignores_authors_without_a_book():
    out = build_releases([
        book("b", "Zweites", "2027-02-01"),
        book("a", "Erstes: Roman", "2026-12-26"),
        book("a2", "Erstes", "2027-01-10", media="audiobook", monitored=True),
        book("x", "Death Note", "2026-12-20", author=9),
        book("n", "Ohne Datum", "None"),
    ], AUTHORS, TODAY)
    assert [(r["title"], r["date"], r["released"], r["media_types"], r["wanted"]) for r in out] == [
        ("Erstes", "2026-12-26", True, ["audiobook", "ebook"], True),
        ("Zweites", "2027-02-01", False, ["ebook"], False)]
    assert build_releases([book("r", "Bild", "2027-01-01", images=[{"coverType": "cover", "url": "/x.jpg", "remoteUrl": "https://shop/x.jpg"}])],
                          AUTHORS, TODAY)[0]["cover"] == "https://shop/x.jpg"
    assert out[0]["key"] == "a" and out[0]["cover"].startswith("/MediaCover/") and out[0]["author"] == "Andreas Suchanek"


def test_the_library_decides_whose_books_count():
    shelf = {"tsugumiohba": {"deathnote"}}                   # e.g. imported from tolino: Chaptarr has no file of this author
    out = build_releases([book("x", "Death Note (Band 1)", "2026-12-20", author=9), book("y", "Bakuman: Roman", "2026-12-21", author=9)],
                         AUTHORS, TODAY, shelf)
    assert [(r["title"], r["have"]) for r in out] == [("Death Note (Band 1)", True), ("Bakuman", False)]


def chaptarr(mock, *books, shelf=()):
    mock.clear_requests()
    mock.get(f"{ABS}/api/libraries", json={"libraries": [{"id": "L1", "mediaType": "book"}, {"id": "P", "mediaType": "podcast"}]}, headers=JSON)
    mock.get(f"{ABS}/api/libraries/L1/items", headers=JSON, json={"results": [
        {"media": {"metadata": {"title": t, "authorName": a}}} for t, a in shelf]})
    mock.get(f"{CHAPTARR}/api/v1/calendar", json=list(books), headers=JSON)
    mock.get(f"{CHAPTARR}/api/v1/author", json=AUTHORS, headers=JSON)


@pytest.fixture
async def setup(hass, freezer):
    """Sets the integration up with one person; returns their pushes and the job."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to("2026-12-26 11:00:00+00:00")
    calls = async_mock_service(hass, "notify", "handy")

    async def make(**kw):
        entry = MockConfigEntry(domain=DOMAIN, data={**ENTRY_DATA, "rescue_imports": False}, title="Books", subentries_data=[
            await admin_person(hass, **{"notify_service": "notify.handy", "notify_releases": True, **kw})])
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return hass.data[DOMAIN]["releases"], calls
    return make


async def tick(hass, job):
    job._read_at = -10 * RELEASES_CACHE_SECONDS           # the next look asks Chaptarr again
    await job.async_tick()
    await hass.async_block_till_done()


async def test_push_once_on_the_day(hass, setup, aioclient_mock, freezer):
    job, calls = await setup()
    old, new = book("old", "Altes", "2026-12-20"), book("new", "Neues", "2026-12-27")
    chaptarr(aioclient_mock, old, new)
    await tick(hass, job)
    assert calls == []                                       # already out when the switch was turned on
    freezer.move_to("2026-12-26 23:30:00+00:00")             # 0:30 in Berlin: it is out, but people sleep
    await tick(hass, job)
    assert calls == [] and [r["released"] for r in await job.async_list()] == [True, True]       # our day, not UTC's
    freezer.move_to("2026-12-27 08:10:00+00:00")
    await tick(hass, job)
    assert [c.data["message"] for c in calls] == ["„Neues“ von Andreas Suchanek"]
    await tick(hass, job)
    assert len(calls) == 1


async def test_survives_a_restart(hass, setup, aioclient_mock, hass_storage):
    job, calls = await setup()
    chaptarr(aioclient_mock, book("old", "Altes", "2026-12-20"))
    await tick(hass, job)
    assert list(hass_storage["books_releases"]["data"]["known"].values()) == [["old"]]
    job._known = {}
    await job.async_load()
    chaptarr(aioclient_mock, book("old", "Altes", "2026-12-20"), book("late", "Nachzügler", "2026-12-21"))
    await tick(hass, job)
    assert [c.data["message"] for c in calls] == ["„Nachzügler“ von Andreas Suchanek"]


async def test_silent_about_books_that_are_wanted_owned_or_old(hass, setup, aioclient_mock):
    job, calls = await setup()
    chaptarr(aioclient_mock)
    await tick(hass, job)
    chaptarr(aioclient_mock, book("w", "Bestellt", "2026-12-26", monitored=True), book("h", "Schon da", "2026-12-26", hasFiles=True),
             book("o", "Uralt", "2026-10-10"))
    await tick(hass, job)
    assert calls == []


async def test_many_books_are_one_message(hass, setup, aioclient_mock):
    job, calls = await setup()
    chaptarr(aioclient_mock)
    await tick(hass, job)
    chaptarr(aioclient_mock, *(book(f"b{i}", f"Buch {i}", "2026-12-26") for i in range(7)))
    await tick(hass, job)
    assert len(calls) == 1 and calls[0].data["message"].endswith("und 2 weitere")


@pytest.mark.parametrize("off", [{"notify_releases": False}, {"restrict_books": True}, {"notify_service": ""}])
async def test_nobody_wants_it_nobody_asks(hass, setup, aioclient_mock, off):
    job, calls = await setup(**off)
    chaptarr(aioclient_mock, book("n", "Neues", "2026-12-26"))
    await tick(hass, job)
    await tick(hass, job)
    assert calls == [] and aioclient_mock.call_count == 0


async def test_switching_off_and_on_starts_afresh(hass, setup, aioclient_mock, hass_storage):
    job, calls = await setup()
    chaptarr(aioclient_mock)
    await tick(hass, job)
    (person,) = hass.data[DOMAIN]["users"].values()
    person["notify_releases"] = False
    await tick(hass, job)
    assert hass_storage["books_releases"]["data"]["known"] == {}                 # forgotten for good, also after a restart
    person["notify_releases"] = True
    chaptarr(aioclient_mock, book("m", "Zwischendurch", "2026-12-26"))
    await tick(hass, job)
    assert calls == []


async def test_view_caches_and_survives_an_outage(hass, setup, aioclient_mock, hass_client):
    job, _ = await setup()
    client = await hass_client()
    aioclient_mock.get(f"{CHAPTARR}/api/v1/calendar", exc=TimeoutError())
    assert (await client.get("/api/books/releases")).status == 503
    chaptarr(aioclient_mock, book("n", "Neues", "2026-12-26"))
    for _ in range(2):
        r = await client.get("/api/books/releases")
        assert r.status == 200 and [b["title"] for b in (await r.json())["releases"]] == ["Neues"]
    assert aioclient_mock.call_count == 4                    # calendar, authors, and the library (two calls), once
    query = aioclient_mock.mock_calls[0][1].query
    assert query["unmonitored"] == "true" and query["start"] == "2026-09-27" and query["end"] == "2027-12-26"
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{CHAPTARR}/api/v1/calendar", status=500)
    job._read_at = -10 * RELEASES_CACHE_SECONDS
    assert (await client.get("/api/books/releases")).status == 200


async def test_view_is_closed_for_restricted_people(hass, setup, aioclient_mock, hass_client):
    await setup(restrict_books=True, notify_releases=False)
    r = await (await hass_client()).get("/api/books/releases")
    assert r.status == 403 and (await r.json())["code"] == "restricted" and aioclient_mock.call_count == 0


async def test_library_from_audiobookshelf_and_its_outage(hass, setup, aioclient_mock):
    job, calls = await setup()
    chaptarr(aioclient_mock, book("p", "Pause", "2026-12-20", author=9), shelf=[("Death Note", "Takeshi Obata, Tsugumi Ohba")])
    await tick(hass, job)
    assert [r["title"] for r in await job.async_list()] == ["Pause"]
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{CHAPTARR}/api/v1/calendar", json=[book("q", "Quelle", "2026-12-26", author=9)], headers=JSON)
    aioclient_mock.get(f"{CHAPTARR}/api/v1/author", json=AUTHORS, headers=JSON)
    aioclient_mock.get(f"{ABS}/api/libraries", exc=TimeoutError())
    await tick(hass, job)                                    # Audiobookshelf is away: the library known before still counts
    assert [c.data["message"] for c in calls] == ["„Quelle“ von Tsugumi Ohba"]
