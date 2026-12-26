"""Audiobook on a Toniebox figure (toniebox.py): chapters, the queue, who may do it, and what happens when something breaks."""
import asyncio

import pytest
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.books import toniebox
from custom_components.books.const import DOMAIN
from custom_components.books.toniebox import MAX_CHAPTERS, TonieError, describe_book, plan_chapters

from .conftest import ABS, ENTRY_DATA, admin_person
from .test_people_required import login  # noqa: F401 - fixture
from pytest_homeassistant_custom_component.common import MockConfigEntry

JSON = {"Content-Type": "application/json"}
URL = "/api/books/toniebox"
FIG, BLANK = "srv:aabbccdd500304e0", "srv:11223344500304e0"


def files(*seconds):
    return [{"index": i + 1, "ino": f"i{i + 1}", "duration": s, "metadata": {"ext": ".mp3", "size": 3}} for i, s in enumerate(seconds)]


def marks(*starts):
    return [{"start": s, "title": f"K{i + 1}"} for i, s in enumerate(starts)]


@pytest.mark.parametrize("audio, chapters, starts, titles, whole", [
    (files(60, 90), marks(0, 60.4), [0, 60.4], ["K1", "K2"], True),                       # every file is a chapter
    (files(60, 90), [], [0, 60], ["Kapitel 1", "Kapitel 2"], True),                       # none known: the files are the chapters
    (files(60, 90), marks(0), [0, 60], ["Kapitel 1", "Kapitel 2"], True),                 # one "chapter" for the whole book says nothing
    (files(300), marks(0, 60.5, 200), [0, 60.5, 200], ["K1", "K2", "K3"], False),         # one file with chapters inside
    (files(300), [], [0], ["Kapitel 1"], True),
    (files(60, 90), marks(0, 30, 60), [0, 30, 60], ["K1", "K2", "K3"], False),
    (files(300), marks(12, 100), [0, 12, 100], ["Kapitel 1", "K1", "K2"], False),         # what comes before the first chapter is not lost
    (files(300), marks(0, 100, 100.2, 299.9, 400), [0, 100], ["K1", "K2"], False),        # doubles and marks behind the end
    (files(300), marks(0.4, 100), [0, 100], ["K1", "K2"], False),
])
def test_plan(audio, chapters, starts, titles, whole):
    assert plan_chapters(audio, chapters) == (starts, titles, whole)


def test_more_chapters_than_fit_are_joined_shortest_first():
    starts, titles, whole = plan_chapters(files(100_000), marks(*range(0, 44_000, 100)))        # 440 of them, the last one very long
    assert len(starts) == len(titles) == MAX_CHAPTERS and starts[0] == 0 and starts == sorted(starts) and not whole
    lengths = [b - a for a, b in zip(starts, starts[1:])]
    assert max(lengths) <= 800
    assert plan_chapters(files(*[10] * 150), [])[2] is False and len(plan_chapters(files(*[10] * 150), [])[0]) == MAX_CHAPTERS


def item(audio=None, chapters=(), **meta):
    return {"id": "b1", "media": {"metadata": {"title": "Mond: über / Mirabell [1]", "authorName": "Mara Lindholm", **meta},
                                  "audioFiles": files(60, 90) if audio is None else audio, "chapters": list(chapters)}}


def test_book_name_is_safe_and_changes_with_the_audio():
    book = describe_book(item())
    assert book["name"] == f"Mond über Mirabell 1 [{book['key']}]" and book["seconds"] == 150 and book["size"] == 6
    assert describe_book(item())["key"] == book["key"] != describe_book(item(files(60, 91)))["key"]
    assert describe_book(item([*files(60, 90), {"ino": "x", "exclude": True, "duration": 5}]))["seconds"] == 150
    assert len(describe_book(item(title="ü" * 300))["name"].encode()) < 200


@pytest.mark.parametrize("audio, code", [([], "no_audio"), (files(200_000), "too_long"), (files(0), "too_long")])
def test_books_that_cannot_go_on_a_figure(audio, code):
    with pytest.raises(TonieError) as err:
        describe_book(item(audio))
    assert err.value.code == code


class CloudError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code, self.message = code, code


class FakeStudio:
    """The TeddyCloud integration's TagAudio."""

    api_version = 1

    def __init__(self):
        self.servers = {"srv": object()}
        self.figures = {f: {"server": "srv", "ruid": f[4:], "short": s, "kind": k, "name": n, "picture": None, "last": False, "source": "", "playable": True,
                            "content": None, "own": False, "original_safe": safe}
                        for f, s, k, n, safe in ((FIG, "BBAA", "original", "Aladdin", True), (BLANK, "2211", "blank", "", None))}
        self.done, self.gate, self.fail, self.calls, self.files = {}, asyncio.Event(), None, [], []
        self.gate.set()

    async def async_figures(self):
        if self.fail == "unreachable":
            raise CloudError("unreachable")
        return [dict(f) for f in self.figures.values()]

    async def async_resume(self, server, name, progress):
        return self.done.get(name)

    async def async_split(self, source, starts, out):
        self.calls.append(("split", len(source), starts))
        made = [out / f"{i}.mka" for i in range(len(starts))]
        for m in made:
            m.write_bytes(b"cut")
        return made

    async def async_convert(self, server, name, parts, progress):
        self.files = [(p.name, p.read_bytes()) for p in parts]
        progress("upload", 0)
        progress("encode", 70)
        await self.gate.wait()
        if self.fail:
            raise CloudError(self.fail)
        self.calls.append(("convert", name))
        self.done[name] = "TAF"
        return "TAF"

    async def async_describe(self, *args):
        self.calls.append(("describe", *args[3:]))

    async def async_assign(self, server, ruid, name):
        source = f"lib://hoerbuecher/{name}.taf"
        self.figures[f"{server}:{ruid}"] |= {"source": source, "own": True, "content": name, "original_safe": None}
        return source

    async def async_release(self, server, ruid):
        self.calls.append(("release", ruid))
        self.figures[f"{server}:{ruid}"] |= {"source": "", "own": False, "content": None}

    async def async_set_name(self, ruid, name):
        self.figures[f"srv:{ruid}"]["name"] = name


@pytest.fixture
def cloud(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    studio = FakeStudio()
    hass.data["teddycloud"] = {"_tag_audio": studio}
    return studio


@pytest.fixture
def shelf(aioclient_mock):
    def fill(book=None, content=b"abc"):
        aioclient_mock.clear_requests()
        aioclient_mock.get(f"{ABS}/api/items/b1", json=book or item(), headers=JSON)
        for i in (1, 2):
            aioclient_mock.get(f"{ABS}/api/items/b1/file/i{i}", content=content)
        aioclient_mock.get(f"{ABS}/api/items/b1/cover", content=b"jpg")
    fill()
    return fill


@pytest.fixture
async def client(hass, cloud, shelf, setup_entry, hass_client):
    return await hass_client()


async def _post(client, **body):
    resp = await client.post(URL, json=body)
    return resp.status, await resp.json()


async def _status(client):
    return await (await client.get(URL + "?item_id=b1")).json()


async def _settle(hass):
    """Until all jobs are done, or the running one stands at the closed gate."""
    jobs, gate = hass.data[DOMAIN]["toniebox"], hass.data["teddycloud"]["_tag_audio"].gate
    for _ in range(300):
        await asyncio.sleep(0.01)
        if jobs._worker is None or jobs._worker.done() or (jobs._progress.get("step") == "convert" and not gate.is_set()):
            return
    raise AssertionError("the job hangs")


async def test_book_gets_on_the_figure(hass, client, cloud, tmp_path):
    cloud.gate.clear()
    status, body = await _post(client, action="start", item_id="b1", figure=FIG)
    assert status == 200 and body["job"]["state"] == "running" and body["job"]["figure_name"] == "„Aladdin“"
    await _settle(hass)
    job, = (await _status(client))["jobs"]
    assert (job["state"], job["step"], job["chapter"], job["chapters"], job["percent"]) == ("running", "convert", 2, 2, 54)
    assert (await _post(client, action="start", item_id="b1", figure=FIG))[1]["code"] == "busy"
    assert (await _post(client, action="release", figure=FIG))[1]["code"] == "busy"
    assert (await _post(client, action="dismiss", job=job["id"]))[1]["code"] == "running"
    figures = (await (await client.get(URL + "?figures=1")).json())["figures"]
    assert [f["busy"] for f in figures] == [True, False] and "source" not in figures[0]
    cloud.gate.set()
    await _settle(hass)
    assert await _status(client) == {"enabled": True, "jobs": [], "figures": [{"id": FIG, "name": "„Aladdin“"}]}
    assert cloud.files == [("001.mp3", b"abc"), ("002.mp3", b"abc")]                    # whole files, nothing was cut
    assert ("describe", "Mond: über / Mirabell [1]", "Mara Lindholm", ["Kapitel 1", "Kapitel 2"], b"jpg") in cloud.calls
    assert not list((tmp_path / toniebox.TMP_DIR).iterdir())
    figure = (await (await client.get(URL + "?figures=1")).json())["figures"][0]
    assert (figure["content"], figure["item_id"], figure["own"]) == ("Mond: über / Mirabell [1]", "b1", True)


async def test_one_file_is_cut_into_its_chapters(hass, client, cloud, shelf):
    shelf(item(files(300), marks(0, 100, 200)))
    await _post(client, action="start", item_id="b1", figure=BLANK)
    await _settle(hass)
    assert ("split", 1, [0, 100, 200]) in cloud.calls and len(cloud.files) == 3
    assert (await _status(client))["figures"] == [{"id": BLANK, "name": "Figur …2211"}]


async def test_second_figure_does_not_convert_again(hass, client, cloud, aioclient_mock):
    await _post(client, action="start", item_id="b1", figure=FIG)
    await _post(client, action="start", item_id="b1", figure=BLANK)
    await _settle(hass)
    assert len([c for c in cloud.calls if c[0] == "convert"]) == 1 and len((await _status(client))["figures"]) == 2
    assert len([c for c in aioclient_mock.mock_calls if "/file/" in str(c[1])]) == 2


async def test_release(hass, client, cloud):
    await _post(client, action="start", item_id="b1", figure=FIG)
    await _settle(hass)
    assert (await _post(client, action="release", figure=FIG))[0] == 200
    assert ("release", FIG[4:]) in cloud.calls and (await _status(client))["figures"] == []


async def test_change_made_in_teddycloud_is_noticed(hass, client, cloud):
    await _post(client, action="start", item_id="b1", figure=FIG)
    await _settle(hass)
    cloud.figures[FIG] |= {"source": "lib://anderes.taf", "own": False, "content": "anderes"}
    figure = (await (await client.get(URL + "?figures=1")).json())["figures"][0]
    assert (figure["content"], figure["item_id"]) == ("anderes", None) and (await _status(client))["figures"] == []
    await _post(client, action="release", figure=FIG)
    assert not [c for c in cloud.calls if c[0] == "release"]                              # not ours: left alone


async def test_book_deleted_in_teddycloud_is_noticed(hass, client, cloud):
    await _post(client, action="start", item_id="b1", figure=FIG)
    await _settle(hass)
    cloud.figures[FIG]["playable"] = False
    await client.get(URL + "?figures=1")
    assert (await _status(client))["figures"] == []


async def test_original_without_a_copy_needs_a_clear_yes(hass, client, cloud):
    cloud.figures[FIG]["original_safe"] = False
    status, body = await _post(client, action="start", item_id="b1", figure=FIG)
    assert (status, body["code"]) == (409, "original_unsafe") and hass.data[DOMAIN]["toniebox"].jobs == []
    assert (await _post(client, action="start", item_id="b1", figure=FIG, accept_loss=True))[0] == 200
    await _settle(hass)


@pytest.mark.parametrize("code", ["encode_failed", "unreachable"])
async def test_failure_is_kept_until_dismissed_or_tried_again(hass, client, cloud, code):
    cloud.gate.clear()
    await _post(client, action="start", item_id="b1", figure=FIG)
    await _settle(hass)
    cloud.fail = code
    cloud.gate.set()
    await _settle(hass)
    job, = (await _status(client))["jobs"]
    assert (job["state"], job["code"]) == ("failed", code) and cloud.figures[FIG]["source"] == ""
    cloud.fail = None
    assert (await _post(client, action="start", item_id="b1", figure=BLANK))[0] == 200
    await _settle(hass)
    assert (await _status(client))["jobs"] == []


async def test_incomplete_download_is_not_put_on_a_figure(hass, client, cloud, shelf):
    shelf(content=b"ab")
    await _post(client, action="start", item_id="b1", figure=FIG)
    await _settle(hass)
    job, = (await _status(client))["jobs"]
    assert job["code"] == "abs_error" and cloud.files == []
    assert (await _post(client, action="dismiss", job=job["id"]))[0] == 200 and (await _status(client))["jobs"] == []


async def test_full_disk_is_noticed_before_the_download(hass, client, cloud, monkeypatch, aioclient_mock):
    from types import SimpleNamespace
    monkeypatch.setattr(toniebox.shutil, "disk_usage", lambda p: SimpleNamespace(free=100))
    await _post(client, action="start", item_id="b1", figure=FIG)
    await _settle(hass)
    assert (await _status(client))["jobs"][0]["code"] == "no_space"
    assert not [c for c in aioclient_mock.mock_calls if "/file/" in str(c[1])]


async def test_one_broken_book_does_not_stop_the_next(hass, client, cloud, aioclient_mock):
    real, seen = cloud.async_resume, []

    async def resume(*args):
        seen.append(1)
        if len(seen) == 1:
            raise RuntimeError("bug")
        return await real(*args)
    cloud.async_resume = resume
    jobs = hass.data[DOMAIN]["toniebox"]
    base = {"title": "x", "user": next(iter(hass.data[DOMAIN]["users"])), "state": "waiting", "figure_name": "x"}
    jobs.jobs = [{**base, "id": "1", "item_id": "b2", "figure": FIG}, {**base, "id": "2", "item_id": "b1", "figure": BLANK}]
    aioclient_mock.get(f"{ABS}/api/items/b2", json=item(), headers=JSON)
    assert (await _status(client))["jobs"][0]["ahead"] == 1
    jobs._wake()
    await _settle(hass)
    assert [(j["item_id"], j["code"]) for j in jobs.jobs] == [("b2", "internal")]
    assert [f["id"] for f in (await _status(client))["figures"]] == [BLANK]


async def test_job_goes_on_after_a_restart(hass, client, cloud, hass_storage):
    cloud.gate.clear()
    await _post(client, action="start", item_id="b1", figure=FIG)
    await _settle(hass)
    jobs = hass.data[DOMAIN]["toniebox"]
    jobs._worker.cancel()
    cloud.gate.set()
    again = toniebox.TonieJobs(hass)
    hass.data[DOMAIN]["toniebox"] = again
    assert hass_storage["books_toniebox"]["data"]["jobs"][0]["state"] == "running"
    await again.async_load()
    await _settle(hass)
    assert (await _status(client))["figures"] and again.jobs == []


async def test_finished_in_teddycloud_while_home_assistant_was_down(hass, client, cloud):
    cloud.done[describe_book(item())["name"]] = "TAF"
    await _post(client, action="start", item_id="b1", figure=FIG)
    await _settle(hass)
    assert [c[0] for c in cloud.calls] == ["describe"] and (await _status(client))["figures"]       # nothing converted, but it has its title


async def test_push_when_it_took_a_while(hass, cloud, shelf, hass_client, monkeypatch):
    calls = async_mock_service(hass, "notify", "handy")
    entry = MockConfigEntry(domain=DOMAIN, data=dict(ENTRY_DATA), subentries_data=[await admin_person(hass, notify_service="notify.handy")])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    client = await hass_client()
    await _post(client, action="start", item_id="b1", figure=FIG)
    await _settle(hass)
    assert calls == []
    monkeypatch.setattr(toniebox, "PUSH_AFTER_S", 0)
    await _post(client, action="start", item_id="b1", figure=BLANK)
    await _settle(hass)
    await hass.async_block_till_done()
    assert [c.data["message"] for c in calls] == ["„Mond: über / Mirabell [1]“ ist fertig: Figur …2211."]


async def test_name_a_figure(hass, client, cloud):
    await _post(client, action="start", item_id="b1", figure=BLANK)
    await _settle(hass)
    assert (await _post(client, action="name", figure=BLANK, name="Eule"))[0] == 200
    assert cloud.figures[BLANK]["name"] == "Eule" and (await _status(client))["figures"][0]["name"] == "„Eule“"


@pytest.mark.parametrize("body, status, code", [
    ({"action": "start", "item_id": "../me", "figure": FIG}, 400, "bad_request"),
    ({"action": "start", "item_id": "b1", "figure": "srv:0000000000000000"}, 404, "unknown_figure"),
    ({"action": "start", "item_id": "b1"}, 404, "unknown_figure"),
    ({"action": "release", "figure": "x"}, 404, "unknown_figure"),
    ({"action": "start", "item_id": 5, "figure": FIG}, 400, "bad_request"),
    ({"action": "format"}, 400, "bad_request"),
])
async def test_nonsense_is_refused(client, body, status, code):
    got, answer = await _post(client, **body)
    assert (got, answer["code"]) == (status, code)


async def test_teddycloud_down(client, cloud):
    cloud.fail = "unreachable"
    resp = await client.get(URL + "?figures=1")
    assert resp.status == 503 and (await resp.json())["code"] == "unreachable"


async def test_off_without_the_teddycloud_integration(hass, client):
    hass.data.pop("teddycloud")
    assert await _status(client) == {"enabled": False}
    assert (await _post(client, action="start", item_id="b1", figure=FIG))[0] == 503


async def test_off_for_restricted_people(hass, cloud, shelf, hass_client, aioclient_mock):
    entry = MockConfigEntry(domain=DOMAIN, data=dict(ENTRY_DATA), subentries_data=[await admin_person(hass, restrict_books=True, abs_token="x")])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    client = await hass_client()
    assert await _status(client) == {"enabled": False}
    status, body = await _post(client, action="start", item_id="b1", figure=FIG)
    assert (status, body["code"]) == (403, "restricted") and not aioclient_mock.mock_calls


async def test_the_book_is_read_with_the_persons_own_token(hass, cloud, shelf, hass_client, aioclient_mock):
    entry = MockConfigEntry(domain=DOMAIN, data=dict(ENTRY_DATA), subentries_data=[await admin_person(hass, abs_token="mine")])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _post(await hass_client(), action="start", item_id="b1", figure=FIG)
    await _settle(hass)
    assert {c[3]["Authorization"] for c in aioclient_mock.mock_calls if "/items/" in str(c[1])} == {"Bearer mine"}
