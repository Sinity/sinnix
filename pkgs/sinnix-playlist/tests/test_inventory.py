from __future__ import annotations

import io
import json
import types

import numpy as np
from conftest import thumbnail
from PIL import Image
from sinnix_playlist import inventory, tracks
from sinnix_playlist.inventory import Inventory
from sinnix_rank_learn import images


def page(*rows):
    return {
        "entries": [
            {
                "id": video,
                "title": title,
                "channel": maker,
                "channel_id": maker and f"UC{maker}",
                "duration": 200,
                "view_count": 10,
            }
            for video, title, maker in rows
        ]
    }


FIRST = page(
    ("aaaaaaaaaaa", "Low Tide", "Ann"),
    ("bbbbbbbbbbb", "Paper Moon", "Bo"),
    ("aaaaaaaaaaa", "Low Tide", "Ann"),
    ("ccccccccccc", "[Private video]", None),
    ("ddddddddddd", None, None),
    ("eeeeeeeeeee", "Glass", "Eve"),
)


def test_copies_and_missing_videos_keep_their_own_entries():
    rows = inventory.from_page(FIRST)
    assert [r["name"] for r in rows][:3] == [
        "aaaaaaaaaaa#1",
        "bbbbbbbbbbb#1",
        "aaaaaaaaaaa#2",
    ]
    assert [r["state"] for r in rows] == [
        "ok",
        "ok",
        "ok",
        "private",
        "unavailable",
        "ok",
    ]


def test_the_page_is_read_without_media_account_or_personal_settings():
    asked = []

    def run(command, **_):
        asked.append(command)
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(FIRST), stderr="")

    assert len(inventory.read_page("PLx", run)) == 6
    assert {"--flat-playlist", "--no-cookies", "--ignore-config"} <= set(asked[0])


def test_a_second_reading_reports_only_what_changed(tmp_path):
    store = Inventory(tmp_path)
    first = store.add(inventory.from_page(FIRST), "page")
    assert len(first["added"]) == 6
    same = store.add(inventory.from_page(FIRST), "page")
    assert not any(same.values())
    assert len(store.readings.read_text().splitlines()) == 1

    later = page(
        ("eeeeeeeeeee", "Glass", "Eve"),
        ("aaaaaaaaaaa", "Low Tide", "Ann"),
        ("bbbbbbbbbbb", "[Deleted video]", None),
        ("ccccccccccc", "[Private video]", None),
        ("ddddddddddd", None, None),
        ("fffffffffff", "New", "Fay"),
    )
    found = store.add(inventory.from_page(later), "page")
    assert [r["name"] for r in found["added"]] == ["fffffffffff#1"]
    assert [r["name"] for r in found["removed"]] == ["aaaaaaaaaaa#2"]
    assert [r["name"] for r in found["moved"]] == ["eeeeeeeeeee#1"]
    assert [r["video"] for r in found["changed"]] == ["bbbbbbbbbbb"]
    # What was known about a deleted video is still known.
    assert Inventory(tmp_path).videos()["bbbbbbbbbbb"]["title"] == "Paper Moon"


def test_changing_view_counts_do_not_grow_the_files(tmp_path):
    store = Inventory(tmp_path)
    store.add(inventory.from_page(FIRST), "page")
    size = store.facts.stat().st_size
    busier = page(("aaaaaaaaaaa", "Low Tide", "Ann"))
    busier["entries"][0]["view_count"] = 99
    store.learn("aaaaaaaaaaa", "page", {"views": 99, "title": "Low Tide"})
    assert store.facts.stat().st_size == size


def test_the_api_reading_names_entries_and_links_to_the_page_reading(youtube, tmp_path):
    fake = youtube(count=5, videos={"e0": "same", "e4": "same"})
    rows = inventory.from_api(fake.api().entries("PLsynthetic"))
    assert [r["id"] for r in rows] == ["e0", "e1", "e2", "e3", "e4"]
    assert [r["name"] for r in rows if r["video"] == "same"] == ["same#1", "same#2"]
    store = Inventory(tmp_path)
    listing = page(*((r["video"], r["title"], r["channel"]) for r in rows))
    store.add(inventory.from_page(listing), "page")
    # The same playlist read another way is not a change to it.
    found = store.add(rows, "api")
    assert not (found["added"] or found["removed"] or found["moved"])
    assert store.entries()[0]["id"] == "e0"


def test_a_thumbnail_is_fetched_once_in_the_largest_size_there_is(tmp_path):
    store, asked = Inventory(tmp_path), []

    def get(url):
        asked.append(url.rsplit("/", 1)[1])
        return thumbnail(url)

    kept = store.fetch_picture("aaaaaaaaaaa", get)
    assert kept.read_bytes() == thumbnail(
        "https://i.ytimg.com/vi/aaaaaaaaaaa/hq720.jpg"
    )
    store.fetch_picture("aaaaaaaaaaa", get)
    assert asked == ["maxresdefault.jpg", "hq720.jpg"]


def test_black_bars_are_cut_off_but_a_dark_or_square_picture_is_not(tmp_path):
    def kept(name, picture):
        out = io.BytesIO()
        picture.save(out, "JPEG", quality=90)
        store = Inventory(tmp_path / name)
        path = store.fetch_picture("aaaaaaaaaaa", lambda _: out.getvalue())
        return images.decode(path), path.read_bytes() == out.getvalue()

    barred = Image.new("RGB", (640, 480))
    barred.paste((200, 90, 40), (0, 60, 640, 420))
    cut, same = kept("barred", barred)
    assert cut.size == (640, 360) and not same
    assert np.asarray(cut).min() > 20
    assert kept("full", Image.new("RGB", (640, 480), (200, 90, 40)))[1]
    assert kept("wide and black", Image.new("RGB", (1280, 720)))[1]
    # A bar on one side only is part of the picture.
    barred.paste((200, 90, 40), (0, 420, 640, 480))
    assert kept("one", barred)[1]


def test_a_damaged_thumbnail_is_not_kept(tmp_path):
    whole = thumbnail("https://i.ytimg.com/vi/aaaaaaaaaaa/hq720.jpg")
    for data in (whole[: len(whole) // 2], b"\xff\xd8", b"<html>no</html>"):
        assert (
            Inventory(tmp_path).fetch_picture("aaaaaaaaaaa", lambda _, data=data: data)
            is None
        )
    assert not list(tmp_path.glob("**/*.jpg"))


def test_details_ask_only_for_videos_that_lack_them(tmp_path):
    store = Inventory(tmp_path)
    store.add(inventory.from_page(FIRST), "page")
    assert store.lacking() == ["aaaaaaaaaaa", "bbbbbbbbbbb", "eeeeeeeeeee"]
    store.learn("bbbbbbbbbbb", "page", {"published": "2026-01-02"})
    assert store.lacking() == ["aaaaaaaaaaa", "eeeeeeeeeee"]


def test_durations_and_days_are_read_from_both_sources():
    assert inventory._seconds("PT1H2M3S") == 3723
    assert inventory._seconds("P0D") == 0
    assert inventory._day("20260102") == "2026-01-02"
    assert inventory._day("2026-01-02T03:04:05Z") == "2026-01-02"


def songs(*rows):
    return {f"v{i}": {"title": t, "channel": c} for i, (t, c) in enumerate(rows)}


def test_versions_by_one_maker_are_joined_through_their_wrapping():
    videos = songs(
        ("Paper Moon (feat. Ann) | Official Music Video (Extended 4K Remaster)", "Bo"),
        ("Paper Moon (feat. Ann) | Official Music Video (Director's Cut, 4K)", "Bo"),
        ("Paper Moon", "Bo - Topic"),
        ("Bo – Low Tide (Official Music Video)", "Bo"),
        ("NEON | Paper Moon", "Bo"),
        ("NEON | Low Tide", "Bo"),
        ("NEON | Glass", "Eve"),
    )
    family = tracks.versions(videos)
    assert len({family[v] for v in ("v0", "v1", "v2", "v4")}) == 1
    assert family["v3"] == family["v5"] != family["v0"]
    assert tracks.kind(videos["v1"]["title"]) == "director's cut"


def test_an_act_named_before_every_song_is_not_the_song():
    videos = songs(
        ("ACT ONE - Paper Moon (By Night) [Official Music Video]", "Bo"),
        ("ACT ONE - Low Tide [Official Music Video]", "Bo"),
        ("Glass (Slow)", "Bo"),
        ("Glass (Fast)", "Bo"),
    )
    assert tracks.names(videos) == {
        "v0": "paper moon",
        "v1": "low tide",
        "v2": "glass",
        "v3": "glass",
    }


def test_a_name_two_makers_share_is_shown_but_not_joined():
    videos = songs(
        ("So Back", "Ann"), ("So Back (Official Video)", "Bo"), ("Glass", "Eve")
    )
    family = tracks.versions(videos)
    assert family["v0"] != family["v1"]
    assert tracks.shared_names(videos) == {"so back": ["v0", "v1"]}


def test_a_video_without_a_title_is_a_family_of_its_own():
    videos = {"v0": {"title": "", "channel": None}, "v1": {}}
    assert len(set(tracks.versions(videos).values())) == 2
