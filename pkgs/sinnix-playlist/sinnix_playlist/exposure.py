"""When a video of the playlist was on, from two logs on this machine.

The browser log names the video and says whether its tab made a sound, but
only sees the tab in front. The player log has title, position and length of
whatever plays, but no video ID. Read together they say what was on and how
sure that is.

This is evidence of exposure. A video can play to an empty room, or because it
came next. Nothing here is read as liking, and nothing is written to a
preference domain's answers. Both logs are opened for reading only.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
import unicodedata
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

BROWSER = "~/.local/share/activitywatch/aw-server-rust/sqlite.db"
PLAYER = "/realm/activity/desktop/media"

#: The player log repeats itself every 60 s while something plays. A longer
#: silence than this is a gap in the log, not playback.
HEARTBEAT = 90.0
#: Two lengths of one video differ by rounding only.
SAME_LENGTH = 2.0
#: Spans closer than this are one sitting with the video.
SITTING = 120.0
#: A tab shows the last page's title for a moment after a link is followed.
SETTLED = 10.0

VIDEO = re.compile(
    r"^https?://(www|m|music)\.youtube\.com/(?:watch\?(?:[^#]*&)?v=|shorts/)([\w-]{11})"
)


@dataclass(frozen=True)
class Tab:
    start: float
    end: float
    video: str
    title: str
    audible: bool
    site: str


@dataclass(frozen=True)
class Playing:
    start: float
    end: float
    title: str
    length: float | None
    #: Seconds by which the position moved, or the clock where it restarted.
    moved: float


def norm(title: str | None) -> str:
    text = unicodedata.normalize("NFKC", html.unescape(title or ""))
    return re.sub(r"\s+", " ", text).strip().casefold()


def tab_title(title: str) -> str:
    """The video's title in a tab's: without a count of messages and the site."""
    title = re.sub(r"^\(\d+\)\s*", "", title or "")
    title = title.split(" | YouTube Music")[0]
    return norm(re.sub(r"\s+-\s+YouTube(?: Music)?$", "", title))


# Reading.
def tabs(database: Path) -> list[Tab]:
    """Every YouTube video the browser had in front, oldest first."""
    uri = f"file:{Path(database).expanduser()}?mode=ro"
    out = []
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        rows = connection.execute(
            "SELECT e.starttime, e.endtime, e.data FROM events e"
            " JOIN buckets b ON b.id = e.bucketrow"
            " WHERE b.type = 'web.tab.current' AND e.data LIKE '%youtube.com/%'"
        )
        for start, end, data in rows:
            row = json.loads(data)
            found = VIDEO.match(row.get("url") or "")
            if found and not row.get("incognito"):
                out.append(
                    Tab(
                        start / 1e9,
                        end / 1e9,
                        found.group(2),
                        tab_title(row.get("title") or ""),
                        bool(row.get("audible")),
                        "music" if found.group(1) == "music" else "video",
                    )
                )
    finally:
        connection.close()
    return sorted(out, key=lambda t: t.start)


def in_use(database: Path) -> list[tuple[float, float]]:
    """When keyboard or mouse were used. Someone watching uses neither."""
    uri = f"file:{Path(database).expanduser()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        rows = connection.execute(
            "SELECT e.starttime, e.endtime, e.data FROM events e"
            " JOIN buckets b ON b.id = e.bucketrow WHERE b.type = 'afkstatus'"
        )
        return union(
            (start / 1e9, end / 1e9)
            for start, end, data in rows
            if json.loads(data).get("status") == "not-afk"
        )
    finally:
        connection.close()


def player_rows(folder: Path) -> Iterator[tuple[float, dict]]:
    for path in sorted(Path(folder).glob("mpris-2*.jsonl")):
        with path.open(errors="replace") as lines:
            for line in lines:
                try:
                    row = json.loads(line)
                    yield float(row["ts"]), row["payload"]
                except (ValueError, KeyError, TypeError):
                    continue  # a line cut off by a crash


def playing(rows: Iterable[tuple[float, dict]]) -> list[Playing]:
    """Spans in which one title was playing, each up to the next record."""
    out = []
    before: tuple[float, dict] | None = None
    for at, now in sorted(rows, key=lambda r: r[0]):
        if before and before[1].get("status") == "Playing" and before[1].get("title"):
            start, was = before
            wall = min(at - start, HEARTBEAT)
            moved = wall
            a, b = was.get("position_seconds"), now.get("position_seconds")
            same = now.get("title") == was["title"]
            # A position that went back was restarted or looped; the clock
            # counts. One that hardly moved means it was stuck or loading.
            if same and a is not None and b is not None and 0 <= b - a < wall:
                moved = b - a
            if wall > 0:
                length = was.get("duration_seconds")
                out.append(
                    Playing(start, start + wall, norm(was["title"]), length, moved)
                )
        before = (at, now)
    return out


# Joining.
def titles(seen: list[Tab], videos: dict[str, dict]) -> dict[str, set[str]]:
    """Every video known to carry a title, in the playlist or not."""
    shown: dict[tuple[str, str], float] = defaultdict(float)
    for tab in seen:
        shown[tab.video, tab.title] += tab.end - tab.start
    out = defaultdict(set)
    for (video, title), seconds in shown.items():
        if title and seconds >= SETTLED:
            out[title].add(video)
    for video, row in videos.items():
        if row.get("title"):
            out[norm(row["title"])].add(video)
    return out


def fits(length: float | None, video: dict | None) -> bool | None:
    """Whether a player's length is the video's; None if one is not known."""
    known = (video or {}).get("seconds")
    if not length or not known:
        return None
    return abs(length - known) <= SAME_LENGTH


def by_title(span: Playing, named: dict[str, set[str]], videos: dict) -> set[str]:
    """Videos the span can be, going by title and length alone."""
    return {
        v
        for v in named.get(span.title, ())
        if fits(span.length, videos.get(v)) is not False
    }


@dataclass(frozen=True)
class Match:
    span: Playing
    grade: str
    videos: frozenset[str]


#: What a grade rests on, best first. Only the first two count as exposure.
GRADES = {
    "tab": "the browser showed this video at that moment",
    "title and length": "one known video has this title and this length",
    "several": "more than one video fits",
    "title only": "the title fits, but the length is not known",
    "other length": "the title fits, but the length is another version's or an ad's",
}


def match(span: Playing, near: list[Tab], named, videos) -> Match | None:
    """What a span was, if it may have been a video of the playlist."""
    here = named.get(span.title, set())
    if not here & videos.keys():
        return None
    at_once = {t.video for t in near} & here
    if len(at_once) == 1:
        video = next(iter(at_once))
        if fits(span.length, videos.get(video)) is not False:
            return Match(span, "tab", frozenset(at_once)) if video in videos else None
    able = by_title(span, named, videos)
    if not able:
        return Match(span, "other length", frozenset(here & videos.keys()))
    if len(able) > 1:
        return Match(span, "several", frozenset(able))
    video = next(iter(able))
    if video not in videos:
        return None
    known = fits(span.length, videos[video])
    return Match(span, "title and length" if known else "title only", frozenset(able))


class Near:
    """Tabs in front during a span."""

    def __init__(self, seen: list[Tab]):
        self.seen = seen
        self.starts = [t.start for t in seen]
        self.longest = max((t.end - t.start for t in seen), default=0.0)

    def __call__(self, start: float, end: float) -> list[Tab]:
        first = bisect_left(self.starts, start - self.longest)
        last = bisect_left(self.starts, end)
        return [t for t in self.seen[first:last] if t.end > start]


def union(spans: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    """The same time counted once, however many records cover it."""
    out: list[tuple[float, float]] = []
    for start, end in sorted(spans):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        elif end > start:
            out.append((start, end))
    return out


def total(spans: Iterable[tuple[float, float]]) -> float:
    return sum(end - start for start, end in spans)


def common(a: list[tuple[float, float]], b: list[tuple[float, float]]):
    """The time two unions share."""
    out, i, j = [], 0, 0
    while i < len(a) and j < len(b):
        start, end = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if start < end:
            out.append((start, end))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def blind_test(spans, near: Near, named, videos) -> dict:
    """How often title and length alone name the right video, on spans where
    the browser says which video it was. Spans of one video are not
    independent, so the videos are counted too."""
    right, wrong, undecided = Counter(), Counter(), 0
    for span in spans:
        shown = {t.video for t in near(span.start, span.end) if t.title == span.title}
        if len(shown) != 1:
            continue
        guess = by_title(span, named, videos)
        sure = {v for v in guess if fits(span.length, videos.get(v))}
        if not shown & videos.keys() and not guess & videos.keys():
            continue
        if len(guess) != 1 or guess != sure:
            undecided += 1
        else:
            (right if guess == shown else wrong)[next(iter(shown))] += 1
    return {
        "right": right.total(),
        "wrong": wrong.total(),
        "undecided": undecided,
        "videos_always_right": len(right.keys() - wrong.keys()),
        "videos_ever_wrong": len(wrong),
    }


def agreement(seen: list[Tab], spans: list[Playing], wanted) -> dict | None:
    """How much of the browser's time each way has a player record, while both
    logs were kept."""
    if not spans or not seen:
        return None
    since = min(s.start for s in spans)
    on = union((s.start, s.end) for s in spans)
    out = {}
    for name, audible in (("audible", True), ("silent", False)):
        spent = union(
            (t.start, t.end)
            for t in seen
            if t.audible is audible and t.video in wanted and t.start >= since
        )
        out[name] = {
            "seconds": round(total(spent)),
            "also_playing": round(total(common(spent, on))),
        }
    return out


def report(
    entries: list[dict],
    videos: dict[str, dict],
    seen: list[Tab],
    spans: list[Playing],
    used: list[tuple[float, float]] | None = None,
) -> dict:
    """What is known of each video's exposure, and what is not."""
    wanted = {
        r["video"]: videos.get(r["video"], {}) for r in entries if r["state"] == "ok"
    }
    named, near = titles(seen, wanted), Near(seen)
    matches = [m for s in spans if (m := match(s, near(s.start, s.end), named, wanted))]
    heard: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    front: dict[str, list] = defaultdict(list)
    sites: dict[str, Counter] = defaultdict(Counter)
    for tab in seen:
        if tab.video in wanted:
            front[tab.video].append((tab.start, tab.end))
            if tab.audible:
                heard[tab.video]["browser"].append((tab.start, tab.end))
                sites[tab.video][tab.site] += tab.end - tab.start
    for m in matches:
        if m.grade in ("tab", "title and length"):
            span = m.span
            video = next(iter(m.videos))
            # Only as long as the position moved.
            heard[video][m.grade].append((span.start, span.start + span.moved))
    unsettled = defaultdict(float)
    for m in matches:
        if m.grade not in ("tab", "title and length"):
            for video in m.videos & wanted.keys():
                unsettled[video] += m.span.moved
    rows = {}
    for video, facts in wanted.items():
        by = heard.get(video, {})
        certain = union([*by.get("browser", []), *by.get("tab", [])])
        played = union([*certain, *by.get("title and length", [])])
        seconds = total(played)
        sittings = union((a - SITTING / 2, b + SITTING / 2) for a, b in played)
        rows[video] = {
            "seconds": round(seconds),
            "certain_seconds": round(total(certain)),
            "unsettled_seconds": round(unsettled.get(video, 0.0)),
            "front_seconds": round(total(union(front.get(video, [])))),
            "input_seconds": round(total(common(played, used)))
            if used is not None
            else None,
            "sittings": len(sittings),
            "lengths": round(seconds / facts["seconds"], 2)
            if facts.get("seconds")
            else None,
            "days": len({datetime.fromtimestamp(a).date() for a, _ in played}),
            "first": _when(played[0][0]) if played else None,
            "last": _when(played[-1][1]) if played else None,
            "on_music_site": _share(sites.get(video, Counter())),
        }
    covered = [r for r in rows.values() if r["seconds"]]
    grades = Counter()
    for m in matches:
        grades[m.grade] += m.span.moved
    return {
        "kind": "exposure",
        "means": "a video was playing on this machine; not that it was watched or liked",
        "logs": {
            "browser": _range(seen),
            "player": _range(spans),
        },
        "videos": len(rows),
        "played": len(covered),
        "certain": sum(r["certain_seconds"] > 0 for r in rows.values()),
        "seconds_by_grade": {g: round(grades[g]) for g in GRADES},
        "title_rule": blind_test(spans, near, named, wanted),
        "logs_agree": agreement(seen, spans, wanted),
        "follows_position": _follows(entries, rows),
        "by_video": rows,
    }


def _when(at: float) -> str:
    return datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds")


def _range(rows) -> dict | None:
    if not rows:
        return None
    return {
        "from": _when(min(r.start for r in rows)),
        "to": _when(max(r.end for r in rows)),
        "records": len(rows),
    }


def _share(by: Counter) -> float | None:
    return round(by["music"] / by.total(), 2) if by.total() else None


def _ranks(values: list[float]) -> list[float]:
    order = sorted(values)
    # Equal values share the middle of their ranks.
    first = {v: k for k, v in reversed(list(enumerate(order)))}
    count = Counter(values)
    return [first[v] + (count[v] - 1) / 2 for v in values]


def _follows(entries: list[dict], rows: dict[str, dict]) -> dict | None:
    """Rank correlation of a place in the playlist with time played. Far from
    zero, exposure says more about playing from the top than about taste."""
    place = {}
    for r in entries:
        if r["video"] in rows:
            place.setdefault(r["video"], r["position"])
    if len(place) < 20:
        return None
    a = _ranks([float(p) for p in place.values()])
    b = _ranks([float(rows[v]["seconds"]) for v in place])
    middle = (len(a) - 1) / 2
    top = sum((x - middle) * (y - middle) for x, y in zip(a, b, strict=True))
    size = (
        sum((x - middle) ** 2 for x in a) * sum((y - middle) ** 2 for y in b)
    ) ** 0.5
    return {
        "videos": len(a),
        "rank_correlation": round(top / size, 2) if size else None,
    }


def lines(found: dict) -> list[str]:
    """The report's head in words."""
    grades, rule = found["seconds_by_grade"], found["title_rule"]
    hours = {g: s / 3600 for g, s in grades.items()}
    rows = found["by_video"].values()
    played = sum(r["seconds"] for r in rows) / 3600
    used = sum(r["input_seconds"] or 0 for r in rows) / 3600
    out = [
        f"{found['played']} of {found['videos']} videos were on, {played:.0f} hours in "
        "all. This says that they played, not that anyone watched or liked them.",
        f"Of the player's time, {hours['tab']:.0f} h have the browser's word for which "
        f"video it was and {hours['title and length']:.0f} h only title and length. "
        f"{hours['several'] + hours['title only'] + hours['other length']:.1f} h fit "
        "several videos or none for certain and are left out.",
    ]
    if tried := rule["right"] + rule["wrong"]:
        out.append(
            f"Title and length alone were right {rule['right']} of {tried} times where "
            f"the browser knew; {rule['videos_ever_wrong']} videos were ever mistaken."
        )
    if played:
        out.append(
            f"Keyboard or mouse were in use for {used:.0f} of those hours. The rest can "
            "be watching as well as an empty room."
        )
    place = found["follows_position"]
    if place and place["rank_correlation"] is not None:
        out.append(
            "Rank correlation of a video's place in the playlist with its time on: "
            f"{place['rank_correlation']:+.2f}. Close to -1 or +1, playing follows the "
            "order of the list."
        )
    return out


def familiarity(row: dict | None) -> dict | None:
    """One video's exposure in steps, for use as a control. None means that
    nothing was recorded, which is not the same as never having seen it."""
    if not row or not row["seconds"] or not row["lengths"]:
        return None
    times = row["lengths"]
    step = next(
        s for s in (0.25, 0.5, 1, 2, 4, 8, 16, 32, 64, 128) if times <= s or s == 128
    )
    return {"times": step, "sure": round(row["certain_seconds"] / row["seconds"], 1)}
