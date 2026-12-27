"""The pool admits only pictures it may keep and can trace; no network here."""

from __future__ import annotations

import io
import json
import pathlib
import urllib.error

import numpy as np
import pytest
from PIL import Image
from sinnix_rank_learn import gather, images


def picture(seed: int, size=(3840, 2400), quality=80) -> bytes:
    noise = np.random.default_rng(seed).integers(0, 255, (6, 8, 3), dtype=np.uint8)
    out = io.BytesIO()
    Image.fromarray(noise).resize(size, Image.Resampling.BICUBIC).save(
        out, "JPEG", quality=quality
    )
    return out.getvalue()


def page(name="Lake", licence="cc-by-sa-4.0", **changes):
    meta = {
        "License": licence,
        "LicenseShortName": licence.upper(),
        "Artist": "<b>A. Person</b>",
    }
    meta |= changes.pop("meta", {})
    info = {
        "descriptionurl": f"https://commons.wikimedia.org/wiki/File:{name}.jpg",
        "url": f"https://upload.wikimedia.org/{name}.jpg",
        "thumburl": f"https://thumb.wikimedia.org/{name}.jpg?utm_source=x",
        "mime": "image/jpeg",
        "width": 6000,
        "height": 3750,
        "sha1": "0",
        "extmetadata": {key: {"value": value} for key, value in meta.items()},
    }
    return {"title": f"File:{name}.jpg", "imageinfo": [info | changes]}


RULE = {"kind": "landscape", "want": 3, "search": ["x"]}


def test_a_qualifying_page_keeps_its_provenance():
    row = gather.describe(page(), RULE)
    assert row["creator"] == "A. Person"
    assert row["licence"] == "CC-BY-SA-4.0"
    assert row["page"].endswith("File:Lake.jpg")
    assert row["url"] == "https://thumb.wikimedia.org/Lake.jpg"


@pytest.mark.parametrize(
    "code", ["pd", "cc0", "cc-by-3.0", "cc-by-sa-3.0-de", "cc-by-2.5"]
)
def test_free_licences_pass(code):
    gather.describe(page(licence=code), RULE)


@pytest.mark.parametrize(
    ("changed", "reason"),
    [
        (page(licence="cc-by-nc-4.0"), "licence"),
        (page(licence="cc-by-nd-4.0"), "licence"),
        (page(licence="fair use"), "licence"),
        (page(licence=""), "licence"),
        (page(meta={"Restrictions": "trademarked"}), "other restriction"),
        (page(meta={"Artist": ""}), "no creator"),
        (page(width=1920, height=1200), "too small"),
        (page(width=13000, height=2200), "shape"),
        (page(name="Portrait of a man"), "subject"),
        (page(mime="image/svg+xml"), "format"),
    ],
)
def test_what_does_not_qualify_names_its_reason(changed, reason):
    with pytest.raises(gather.Refused, match=reason):
        gather.describe(changed, RULE)


class Offline(gather.Client):
    """Search results and files from memory."""

    def __init__(self, pages, files):
        super().__init__(sleep=lambda _s: None)
        self.pages, self.files = pages, files

    def search(self, query, count=50):
        return self.pages

    def get(self, url, limit):
        return self.files[url.rsplit("/", 1)[-1].removesuffix(".jpg")]


@pytest.fixture(autouse=True)
def an_idle_machine(monkeypatch):
    """How busy this machine is must not decide how long a test waits."""
    monkeypatch.setattr(gather, "memory_stalling", lambda: False)


def test_a_run_waits_while_memory_is_short(tmp_path, monkeypatch):
    short, waits = [True, True], []
    monkeypatch.setattr(gather, "memory_stalling", lambda: short and short.pop())
    client = Offline([page("one")], {"one": picture(1)})
    client.sleep = waits.append
    pool = gather.Pool(tmp_path, 10**9, avoid=[])
    plan = {"featured": "", "kinds": [RULE]}
    tally = gather.gather(pool, client, plan, 1, say=lambda *a, **k: None)
    assert (waits, tally["added"]) == ([20, 20], 1)


def test_a_run_skips_near_copies_and_corrupt_files_and_continues(tmp_path):
    files = {
        "one": picture(1),
        "copy": picture(1, quality=60),
        "broken": picture(2)[:20_000],
        "two": picture(3),
        "three": picture(4),
    }
    pages = [page(name) | {"index": i} for i, name in enumerate(files)]
    plan = {"featured": "", "kinds": [RULE]}
    pool = gather.Pool(tmp_path, 10**9, avoid=[])
    tally = gather.gather(
        pool, Offline(pages, files), plan, 2, say=lambda *a, **k: None
    )
    assert (tally["added"], tally["near copy"], tally["does not decode"]) == (2, 1, 1)

    again = gather.Pool(tmp_path, 10**9, avoid=[])
    gather.gather(again, Offline(pages, files), plan, 50, say=lambda *a, **k: None)
    rows = gather.read_rows(tmp_path / "manifest.jsonl")
    assert [r["title"] for r in rows] == ["one", "two", "three"]
    assert gather.verify(tmp_path) == []
    (tmp_path / "files" / rows[0]["file"]).write_bytes(b"changed")
    assert any("changed" in problem for problem in gather.verify(tmp_path))


def test_the_size_cap_stops_the_run(tmp_path):
    files = {name: picture(i) for i, name in enumerate("abc")}
    pool = gather.Pool(tmp_path, len(files["a"]), avoid=[])
    gather.gather(
        pool,
        Offline([page(n) for n in files], files),
        {"featured": "", "kinds": [RULE]},
        50,
        say=lambda *a, **k: None,
    )
    assert len(pool.rows) == 1


def test_the_requested_number_is_not_exceeded_across_kinds(tmp_path):
    files = {name: picture(i) for i, name in enumerate("abcdef")}
    plan = {"featured": "", "kinds": [RULE, RULE | {"kind": "sea"}]}
    pool = gather.Pool(tmp_path, 10**9, avoid=[])
    gather.gather(
        pool,
        Offline([page(n) for n in files], files),
        plan,
        2,
        say=lambda *a, **k: None,
    )
    assert len(pool.rows) == 2


def test_a_withdrawn_picture_is_gone_and_not_collected_again(tmp_path):
    files = {name: picture(i) for i, name in enumerate("ab")}
    plan = {"featured": "", "kinds": [RULE]}
    pages = [page(n) for n in files]
    quiet = {"say": lambda *a, **k: None}
    gather.gather(
        gather.Pool(tmp_path, 10**9, avoid=[]), Offline(pages, files), plan, 50, **quiet
    )
    first = gather.items(tmp_path)[0]
    assert gather.withdraw(tmp_path, [first["id"]], "a chart") == ["a"]
    assert not pathlib.Path(first["image"]).exists()
    again = gather.Pool(tmp_path, 10**9, avoid=[])
    gather.gather(again, Offline(pages, files), plan, 50, **quiet)
    assert [i["label"] for i in gather.items(tmp_path)] == ["b (A. Person)"]
    assert gather.verify(tmp_path) == []
    assert gather.summary(tmp_path)["refused"] == {"withdrawn: a chart": 1}
    with pytest.raises(SystemExit, match="names 0 pictures"):
        gather.withdraw(tmp_path, [first["id"]], "again")


def test_items_carry_identity_and_source(tmp_path):
    pool = gather.Pool(tmp_path, 10**9, avoid=[])
    row = pool.add(gather.describe(page(), RULE), picture(5))
    (item,) = gather.items(tmp_path)
    assert item["id"] == row["sha256"][:12]
    assert item["pool"] == "discovery"
    assert json.loads(json.dumps(item))["page"] == row["page"]


def test_the_client_waits_as_long_as_the_server_asks():
    waits, calls = [], []

    def open_url(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise urllib.error.HTTPError(
                request.full_url, 429, "slow", {"Retry-After": "42"}, None
            )
        return io.BytesIO(b"ok")

    client = gather.Client(spacing=0, open_url=open_url, sleep=waits.append)
    assert client.get("https://upload.wikimedia.org/a", 10) == b"ok"
    assert 42 in waits
    with pytest.raises(gather.Refused, match="other host"):
        client.get("https://wikimedia.org.example.com/a", 10)


def test_a_busy_search_is_retried_not_read_as_no_results():
    replies = [
        {"error": {"code": "cirrussearch-too-busy-error"}},
        {"query": {"pages": [page()]}},
    ]
    waits = []
    client = gather.Client(
        spacing=0,
        sleep=waits.append,
        open_url=lambda request, timeout: io.BytesIO(
            json.dumps(replies.pop(0)).encode()
        ),
    )
    assert len(client.search("anything")) == 1
    assert 5 in waits


def test_features_name_what_they_measure():
    dark = Image.new("RGB", (400, 225), (5, 5, 20))
    sunset = Image.new("RGB", (400, 225), (240, 120, 30))
    a, b = images.picture_features(dark), images.picture_features(sunset)
    assert a["dark_share"] == 1 and b["dark_share"] == 0
    assert b["warmth"] > 0.5 > a["warmth"]
    assert a["detail"] == b["detail"] == 0
    assert images.screen_fit(3840, 2160) == {"enlarge": 1.0, "cropped": 0.0}
