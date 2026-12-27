"""What is in the playlist: every entry, read as metadata only.

An entry is an occurrence. The same video can stand in a playlist twice, and
an entry whose video was deleted or made private still holds its place. The
API names each entry; the public page does not, so entries read from the page
are called `video#1`, `video#2` and cannot be used for writing.
"""

from __future__ import annotations

import io
import json
import subprocess
import urllib.error
import urllib.request
from collections import Counter, deque
from pathlib import Path

import numpy as np
from sinnix_lib.atomic import atomic_publish
from sinnix_lib.ledger import append_jsonl, iter_jsonl, utc_ts
from sinnix_rank_learn import images

from .moves import staying
from .youtube import Listed

#: Mean brightness, of 255, up to which a row of pixels counts as a black bar.
BLACK = 12
GONE = {
    "[Private video]": "private",
    "[Deleted video]": "deleted",
    "Private video": "private",
    "Deleted video": "deleted",
}
PAGE_COMMAND = ("yt-dlp", "--ignore-config", "--no-warnings")
THUMBNAILS = ("maxresdefault", "hq720", "sddefault", "hqdefault")


def _numbered(rows: list[dict]) -> list[dict]:
    seen = Counter()
    for position, row in enumerate(rows):
        seen[row["video"]] += 1
        row["position"] = position
        row["name"] = f"{row['video']}#{seen[row['video']]}"
    return rows


def from_api(listed: list[Listed]) -> list[dict]:
    rows = []
    for item in listed:
        state = GONE.get(item.title) if item.channel_id is None else None
        rows.append(
            {
                "id": item.id,
                "video": item.video,
                "title": "" if state else item.title,
                "channel": item.channel,
                "channel_id": item.channel_id,
                "added": item.added,
                "note": item.note,
                "state": state or "ok",
            }
        )
    named = _numbered(rows)
    for row, item in zip(named, listed, strict=True):
        row["position"] = item.position
    return named


def from_page(listing: dict) -> list[dict]:
    rows = []
    for entry in listing.get("entries") or []:
        title = entry.get("title") or ""
        state = GONE.get(title)
        if not state and not title and not entry.get("channel_id"):
            state = "unavailable"
        rows.append(
            {
                "id": None,
                "video": entry["id"],
                "title": "" if state else title,
                "channel": entry.get("channel"),
                "channel_id": entry.get("channel_id"),
                "seconds": entry.get("duration"),
                "views": entry.get("view_count"),
                "state": state or "ok",
            }
        )
    return _numbered(rows)


def read_page(playlist: str, run=subprocess.run) -> list[dict]:
    """The public listing, without an account and without any media."""
    url = f"https://www.youtube.com/playlist?list={playlist}"
    done = run(
        [*PAGE_COMMAND, "--no-cookies", "--flat-playlist", "--dump-single-json", url],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if done.returncode:
        raise RuntimeError(
            "the playlist page could not be read: "
            + (done.stderr.strip().splitlines() or ["no reason given"])[-1][:300]
        )
    return from_page(json.loads(done.stdout))


def difference(before: list[dict], after: list[dict]) -> dict[str, list]:
    """What happened between two readings, entry by entry."""
    # Only two API readings name entries; otherwise count occurrences.
    key = "id" if all(r["id"] for r in [*before, *after]) else "name"
    old, new = {r[key]: r for r in before}, {r[key]: r for r in after}
    shared = [k for k in old if k in new]
    kept = staying(shared, [k for k in new if k in old])
    changed = [
        k
        for k in shared
        if any(old[k].get(f) != new[k].get(f) for f in ("title", "state"))
    ]
    return {
        "added": [new[k] for k in new if k not in old],
        "removed": [old[k] for k in old if k not in new],
        "moved": [new[k] for k in shared if k not in kept],
        "changed": [new[k] | {"was": old[k]} for k in changed],
    }


STEADY = ("id", "video", "position", "title", "state", "note", "channel_id")


class Inventory:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.readings = self.root / "inventory.jsonl"
        self.facts = self.root / "videos.jsonl"
        self.pictures = self.root / "thumbnails"

    def latest(self) -> dict | None:
        return next(iter(deque(iter_jsonl(self.readings), 1)), None)

    def entries(self) -> list[dict]:
        latest = self.latest()
        return latest["entries"] if latest else []

    def add(self, entries: list[dict], source: str) -> dict[str, list]:
        """Keep a reading if it differs from the last, and say how."""
        before = self.entries()
        found = difference(before, entries)
        steady = [
            [[r.get(f) for f in STEADY] for r in rows] for rows in (before, entries)
        ]
        if steady[0] != steady[1]:
            append_jsonl(
                self.readings,
                {"v": 1, "at": utc_ts(), "source": source, "entries": entries},
                mode=0o600,
                fsync=True,
                ensure_ascii=False,
            )
        for row in entries:
            facts = {k: row.get(k) for k in ("seconds", "views", "added")}
            if row["state"] == "ok":
                facts |= {k: row.get(k) for k in ("title", "channel", "channel_id")}
            self.learn(row["video"], source, facts)
        return found

    def videos(self) -> dict[str, dict]:
        """All that is known per video. Facts outlive the video itself."""
        if not hasattr(self, "_videos"):
            self._videos: dict[str, dict] = {}
            for row in iter_jsonl(self.facts):
                self._videos.setdefault(row["video"], {}).update(row["facts"])
        return self._videos

    def learn(self, video: str, source: str, facts: dict) -> bool:
        """Add facts that are new; a view count alone is not worth a line."""
        facts = {k: v for k, v in facts.items() if v is not None}
        known = self.videos().setdefault(video, {})
        news = {k: v for k, v in facts.items() if known.get(k) != v}
        if not set(news) - ({"views", "likes"} & set(known)):
            return False
        append_jsonl(
            self.facts,
            {"at": utc_ts(), "video": video, "source": source, "facts": news},
            mode=0o600,
            ensure_ascii=False,
        )
        known.update(news)
        return True

    def picture(self, video: str) -> Path | None:
        path = self.pictures / f"{video}.jpg"
        return path if path.is_file() else None

    def fetch_picture(self, video: str, get=None) -> Path | None:
        """The largest thumbnail YouTube has, fetched once."""
        for name in THUMBNAILS if not self.picture(video) else ():
            data = (get or _fetch)(f"https://i.ytimg.com/vi/{video}/{name}.jpg")
            if data and (whole := _whole(data)):
                self.pictures.mkdir(parents=True, exist_ok=True, mode=0o700)
                atomic_publish(self.pictures / f"{video}.jpg", whole, fsync=False)
                break
        return self.picture(video)

    def lacking(self) -> list[str]:
        """Videos without details, such as their date and tags, yet."""
        known = self.videos()
        return list(
            dict.fromkeys(
                r["video"]
                for r in self.entries()
                if r["state"] == "ok" and "published" not in known.get(r["video"], {})
            )
        )


def _fetch(url: str) -> bytes | None:
    try:
        with urllib.request.urlopen(url, timeout=20) as reply:
            data = reply.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise
    return data


def _whole(data: bytes) -> bytes | None:
    """A picture that decodes to its end, since half a file would stay for good.

    Old uploads only have a 4:3 thumbnail, with black bars above and below a
    wide picture. The bars are cut off: they would make the picture smaller
    beside others and count as darkness.
    """
    try:
        picture = images.decode(data)
    except (OSError, ValueError, SyntaxError):
        return None
    wide, high = picture.size
    bar = round((high - wide * 9 / 16) / 2)
    if 3 * wide != 4 * high or bar < 8:
        return data
    light = np.asarray(picture.convert("L"), float).mean(1)
    # The rows next to the picture are blurred by compression.
    if max(light[: bar - 4].max(), light[4 - bar :].max()) > BLACK:
        return data
    out = io.BytesIO()
    picture.crop((0, bar, wide, high - bar)).save(out, "JPEG", quality=95)
    return out.getvalue()


def _day(text) -> str | None:
    text = str(text or "")
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text[:10] or None


def facts_from_api(raw: dict) -> dict:
    snippet, stats = raw["snippet"], raw.get("statistics", {})
    count = lambda k: int(stats[k]) if k in stats else None  # noqa: E731
    return {
        "title": snippet.get("title"),
        "channel": snippet.get("channelTitle"),
        "channel_id": snippet.get("channelId"),
        "published": _day(snippet.get("publishedAt")),
        "tags": snippet.get("tags") or [],
        "category": snippet.get("categoryId"),
        "description": (snippet.get("description") or "")[:2000],
        "seconds": _seconds(raw.get("contentDetails", {}).get("duration")),
        "views": count("viewCount"),
        "likes": count("likeCount"),
    }


def _seconds(duration: str | None) -> int | None:
    """`PT1H2M3S` as seconds."""
    if not duration or not duration.startswith("P"):
        return None
    total, number, scale = 0, "", {"D": 86400, "H": 3600, "M": 60, "S": 1}
    for c in duration[1:]:
        if c.isdigit():
            number += c
        elif c in scale and number:
            total, number = total + int(number) * scale[c], ""
    return total


WANTED = (
    "id,title,channel,channel_id,upload_date,tags,categories,description,"
    "duration,view_count,like_count,artist,track,album"
)


def facts_from_page(raw: dict) -> dict:
    return {
        "title": raw.get("title"),
        "channel": raw.get("channel"),
        "channel_id": raw.get("channel_id"),
        "published": _day(raw.get("upload_date")),
        "tags": raw.get("tags") or [],
        "category": (raw.get("categories") or [None])[0],
        "description": (raw.get("description") or "")[:2000],
        "seconds": raw.get("duration"),
        "views": raw.get("view_count"),
        "likes": raw.get("like_count"),
        "artist": raw.get("artist"),
        "track": raw.get("track"),
        "album": raw.get("album"),
    }


def read_details(videos: list[str], pause: float = 2.0, popen=subprocess.Popen):
    """`(video, facts)` as each public video page is read, slowly."""
    if not videos:
        return
    # A leading hyphen in an ID must not read as an option.
    process = popen(
        [
            *PAGE_COMMAND,
            "--no-cookies",
            "--skip-download",
            "--no-playlist",
            "--ignore-errors",
            "--sleep-requests",
            str(pause),
            "--print",
            f"%(.{{{WANTED}}})j",
            "--batch-file",
            "-",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    with process:
        process.stdin.write(
            "".join(f"https://www.youtube.com/watch?v={v}\n" for v in videos)
        )
        process.stdin.close()
        for line in process.stdout:
            raw = json.loads(line)
            yield raw["id"], facts_from_page(raw)
