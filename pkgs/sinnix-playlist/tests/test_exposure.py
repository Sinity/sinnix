"""Two invented logs of an invented evening."""

from __future__ import annotations

import json
import sqlite3

import pytest
from sinnix_playlist import exposure
from sinnix_playlist.exposure import Playing, Tab

T0 = 1_780_000_000.0
A, B, C, OTHER = ("aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ooooooooooo")
VIDEOS = {
    A: {"title": "First Song", "seconds": 200},
    B: {"title": "Second Song", "seconds": 180},
    C: {"title": "Third Song", "seconds": 240},
}
ENTRIES = [
    {"video": v, "state": "ok", "position": k} for k, v in enumerate([A, B, C, A])
]


def tab(start, end, video, title, audible=True, site="video"):
    return Tab(T0 + start, T0 + end, video, exposure.norm(title), audible, site)


def on(start, seconds, title, length, moved=None):
    moved = seconds if moved is None else moved
    return Playing(
        T0 + start, T0 + start + seconds, exposure.norm(title), length, moved
    )


def read(seen, spans, used=None):
    return exposure.report(ENTRIES, VIDEOS, seen, spans, used)


def test_time_both_logs_saw_is_counted_once():
    found = read(
        [tab(0, 100, A, "First Song"), tab(60, 100, A, "First Song")],
        [on(0, 60, "First Song", 200.4), on(60, 60, "First Song", 200.4)],
    )
    row = found["by_video"][A]
    assert row["seconds"] == row["certain_seconds"] == 120
    assert row["sittings"] == 1 and row["lengths"] == 0.6
    assert found["seconds_by_grade"]["tab"] == 120


def test_a_tab_in_the_background_is_matched_by_title_and_length():
    row = read([], [on(0, 60, "Second Song", 181)])["by_video"][B]
    assert (row["seconds"], row["certain_seconds"]) == (60, 0)


def test_a_silent_tab_is_not_playback():
    row = read([tab(0, 500, A, "First Song", audible=False)], [])["by_video"][A]
    assert (row["seconds"], row["front_seconds"], row["last"]) == (0, 500, None)


@pytest.mark.parametrize(
    ("length", "grade"), [(None, "title only"), (15.0, "other length")]
)
def test_a_title_without_the_right_length_is_not_counted(length, grade):
    # An advertisement carries the video's title and its own length.
    found = read([tab(0, 60, A, "First Song", False)], [on(0, 60, "First Song", 15.0)])
    assert found["by_video"][A]["seconds"] == 0
    found = read([], [on(0, 60, "First Song", length)])
    assert found["seconds_by_grade"][grade] == 60
    assert found["by_video"][A]["seconds"] == 0
    assert found["by_video"][A]["unsettled_seconds"] == 60


def test_a_title_another_video_has_too_is_not_given_to_the_playlist():
    elsewhere = tab(-9000, -8900, OTHER, "First Song")
    found = read([elsewhere], [on(0, 60, "First Song", 200)])
    assert found["seconds_by_grade"]["several"] == 60
    assert found["by_video"][A]["seconds"] == 0
    # The browser settles it, one way or the other.
    here = read(
        [elsewhere, tab(0, 60, A, "First Song")], [on(0, 60, "First Song", 200)]
    )
    assert here["by_video"][A]["seconds"] == 60
    there = read([tab(0, 60, OTHER, "First Song")], [on(0, 60, "First Song", 200)])
    assert there["by_video"][A]["seconds"] == 0
    assert sum(there["seconds_by_grade"].values()) == 0


def test_the_title_rule_is_tested_where_the_answer_is_known():
    found = read(
        [
            tab(0, 60, A, "First Song"),
            tab(100, 160, OTHER, "Second Song"),
            tab(300, 303, C, "Second Song"),  # the last page's title, for a moment
        ],
        [on(0, 60, "First Song", 200), on(100, 60, "Second Song", 180)],
    )
    rule = found["title_rule"]
    assert (rule["right"], rule["wrong"], rule["undecided"]) == (1, 0, 1)
    assert rule["videos_always_right"] == 1


def test_only_what_the_position_confirms_is_played():
    def row(at, position, status="Playing", title="First Song"):
        payload = {"status": status, "title": title, "duration_seconds": 200.0}
        return T0 + at, payload | {"position_seconds": position}

    spans = exposure.playing(
        [
            row(0, 0),
            row(60, 60),  # as the clock
            row(120, 65),  # stuck for most of a minute
            row(180, 3),  # started again: the clock counts
            row(240, 63, "Paused"),
            row(5000, 63, "Paused"),
            row(5010, 63),
            row(9000, 100),  # hours without a record are not playback
        ]
    )
    assert [s.moved for s in spans] == [60, 5, 60, 60, 37]
    assert spans[-1].end - spans[-1].start == exposure.HEARTBEAT


def test_a_page_in_a_playlist_and_the_music_site_name_the_same_video():
    match = exposure.VIDEO.match
    assert match(f"https://www.youtube.com/watch?list=PLx&v={A}&t=3").group(2) == A
    assert match(f"https://music.youtube.com/watch?v={A}").group(1) == "music"
    assert not match(f"https://www.youtube.com/results?search_query=v={A}")
    assert exposure.tab_title("(3) First  Song - YouTube") == "first song"
    assert exposure.tab_title("First Song | YouTube Music - https://x") == "first song"


def test_a_place_in_the_list_can_explain_how_often_a_video_played():
    many = {f"v{k:010d}": {"title": f"T{k}", "seconds": 100} for k in range(30)}
    entries = [{"video": v, "state": "ok", "position": k} for k, v in enumerate(many)]
    seen = [
        tab(k * 1000, k * 1000 + 900 - 30 * k, v, f"T{k}") for k, v in enumerate(many)
    ]
    found = exposure.report(entries, many, seen, [])
    assert found["follows_position"] == {"videos": 30, "rank_correlation": -1.0}


def test_nothing_recorded_is_unknown_and_not_zero():
    found = read([tab(0, 150, A, "First Song")], [])["by_video"]
    assert exposure.familiarity(found[A]) == {"times": 1, "sure": 1.0}
    assert exposure.familiarity(found[B]) is None
    assert exposure.familiarity(None) is None


def test_input_is_reported_apart_from_playing():
    found = read([tab(0, 100, A, "First Song")], [], [(T0 + 90, T0 + 500)])
    assert found["by_video"][A]["input_seconds"] == 10
    assert read([], [])["by_video"][A]["input_seconds"] is None


def test_no_word_of_liking_leaves_the_report():
    text = json.dumps(read([tab(0, 100, A, "First Song")], []))
    assert "not that it was watched or liked" in text
    for word in ("prefer", "favourite", "score", 'rank"', "rating"):
        assert word not in text


@pytest.fixture()
def browser_log(tmp_path):
    path = tmp_path / "sqlite.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE buckets (id INTEGER, name TEXT, type TEXT)")
    db.execute(
        "CREATE TABLE events (bucketrow INTEGER, starttime INTEGER,"
        " endtime INTEGER, data TEXT)"
    )
    db.executemany(
        "INSERT INTO buckets VALUES (?, ?, ?)",
        [(1, "web", "web.tab.current"), (2, "afk", "afkstatus")],
    )
    page = {"title": "First Song - YouTube", "audible": True, "tabCount": 1}
    rows = [
        (1, page | {"url": f"https://www.youtube.com/watch?v={A}", "incognito": False}),
        (1, page | {"url": f"https://www.youtube.com/watch?v={B}", "incognito": True}),
        (1, page | {"url": "https://www.youtube.com/", "incognito": False}),
        (2, {"status": "not-afk"}),
        (2, {"status": "afk"}),
    ]
    db.executemany(
        "INSERT INTO events VALUES (?, ?, ?, ?)",
        [
            (b, int((T0 + k) * 1e9), int((T0 + k + 5) * 1e9), json.dumps(d))
            for k, (b, d) in enumerate(rows)
        ],
    )
    db.commit()
    db.close()
    return path


def test_the_browser_log_is_only_read_and_private_windows_are_left_out(browser_log):
    before = browser_log.read_bytes()
    seen = exposure.tabs(browser_log)
    assert [(t.video, t.title, t.audible) for t in seen] == [(A, "first song", True)]
    assert exposure.in_use(browser_log) == [(T0 + 3, T0 + 8)]
    assert browser_log.read_bytes() == before
    assert [p.name for p in browser_log.parent.iterdir()] == ["sqlite.db"]


def test_a_line_cut_off_by_a_crash_does_not_hide_the_rest(tmp_path):
    good = json.dumps({"ts": T0, "payload": {"status": "Playing", "title": "x"}})
    (tmp_path / "mpris-20260812.jsonl").write_text(good + '\n{"ts": 17\n' + good + "\n")
    (tmp_path / "mpris-index.jsonl").write_text('{"not": "a record"}\n')
    assert len(list(exposure.player_rows(tmp_path))) == 2
