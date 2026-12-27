"""The playlist's videos as items of the three domains.

An item is a video, not an entry: two entries of one video are liked alike.
What the model may learn from is what the public page says about a video. Its
place in the playlist is left out, since that will be the model's own work.
"""

from __future__ import annotations

import json
import math
from collections import Counter

from rank_core import Item, Store
from sinnix_lib.atomic import atomic_publish
from sinnix_rank_learn import contrasts, represent

from . import exposure, tracks, windows
from .home import QUESTIONS, Home

#: Tags are written by uploaders; only those several videos share say anything.
TAGS, SHARED_BY = 12, 8
NOT_TAGS = {"music", "music video", "video", "official", "official video", "song"}


def _clock(seconds: float) -> str:
    minutes, rest = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{rest:02}" if hours else f"{minutes}:{rest:02}"


def _tags(videos: dict[str, dict]) -> dict[str, set[str]]:
    own = {
        v: {tracks.plain(t) for t in row.get("tags") or []} - NOT_TAGS - {""}
        for v, row in videos.items()
    }
    makers = {tracks.channel(row.get("channel")) for row in videos.values()}
    counts = Counter(t for tags in own.values() for t in tags if t not in makers)
    common = {
        t
        for t, n in sorted(counts.items(), key=lambda x: (-x[1], x[0]))[:TAGS]
        if SHARED_BY <= n <= 0.7 * len(videos)
    }
    return {v: tags & common for v, tags in own.items()} | {"": common}


def _features(row: dict, tags: set[str], common: set[str]) -> dict[str, float]:
    out = {}
    if row.get("published"):
        out["release year"] = float(row["published"][:4])
    if row.get("seconds"):
        out["length"] = round(math.log2(row["seconds"]), 3)
    if row.get("views"):
        out["views"] = round(math.log10(row["views"] + 1), 2)
    if common and "tags" in row:
        out |= {f"tagged {t}": float(t in tags) for t in sorted(common)}
    return out


def texts(row: dict) -> str:
    """What a text model reads about a video."""
    return "\n".join(
        filter(
            None,
            (
                row.get("title"),
                row.get("channel"),
                ", ".join((row.get("tags") or [])[:20]),
                (row.get("description") or "")[:600],
            ),
        )
    )


def cut_windows(home: Home) -> dict[str, dict]:
    """The aligned pieces made so far, by video."""
    return {
        path.parent.name: json.loads(path.read_text())
        for path in sorted(home.windows.glob("*/windows.json"))
    }


def exposures(home: Home) -> dict[str, dict]:
    if not home.exposure_file.is_file():
        return {}
    return json.loads(home.exposure_file.read_text())["by_video"]


def items(home: Home) -> list[Item]:
    known = home.inventory.videos()
    entries = home.inventory.entries()
    here = {r["video"] for r in entries if r["state"] == "ok"}
    named = {v: row for v, row in known.items() if row.get("title")}
    families = tracks.versions(named)
    tags = _tags({v: row for v, row in named.items() if v in here})
    pieces, seen = cut_windows(home), exposures(home)
    out = []
    for video, row in named.items():
        picture = home.inventory.picture(video)
        year = (row.get("published") or "")[:4]
        length = _clock(row["seconds"]) if row.get("seconds") else ""
        parts = {"text": f"youtube:{video}:text"}
        if picture:
            parts["thumbnail"] = f"youtube:{video}:thumbnail"
        parts |= windows.ids(video, pieces.get(video))
        meta = {
            "content_id": f"youtube:{video}",
            "family": families[video],
            "creator": (row.get("channel") or "").removesuffix(" - Topic") or None,
            "page": f"https://www.youtube.com/watch?v={video}",
            "about": ", ".join(filter(None, (year, length))),
            "image": str(picture) if picture else None,
            "version": tracks.kind(row["title"]) or "original",
            # What was measured in the file is there for a few videos only. A
            # name that is missing is unknown to the learner, not average.
            "features": _features(row, tags.get(video, set()), tags[""])
            | (windows.summary(pieces[video]) if video in pieces else {}),
            "fragments": parts,
            # How often it was on. A control, never an answer.
            "exposure": exposure.familiarity(seen.get(video)),
            # It cannot be watched, or was taken off the playlist.
            "set_aside": True if video not in here else None,
        }
        meta = {k: v for k, v in meta.items() if v not in (None, "")}
        out.append(Item(id=video, label=row["title"], meta=meta))
    return out


def update(home: Home) -> int:
    """Register what is new or changed, and say how many items that were."""
    wanted, changed = items(home), set()
    for question in QUESTIONS:
        store = Store(home.domain(question))
        have = store.load_items() if store.items_path.exists() else {}
        news = [
            item
            for item in wanted
            if item.id not in have or have[item.id].to_dict() != item.to_dict()
        ]
        store.add_items(news)
        changed |= {item.id for item in news}
    return len(changed)


def vector_jobs(home: Home) -> dict[str, dict]:
    """The lookup file for the shared embedding runner, which stays local."""
    known, pieces = home.inventory.videos(), cut_windows(home)
    out = {}
    for item in items(home):
        if item.meta.get("set_aside"):
            continue
        parts = item.meta["fragments"]
        out[parts["text"]] = {"slot": "text", "text": texts(known[item.id])}
        if "thumbnail" in parts:
            out[parts["thumbnail"]] = {"slot": "image", "file": item.meta["image"]}
        out |= windows.jobs(item.id, pieces.get(item.id), home.windows / item.id)
    prompts = [
        phrase
        for question in QUESTIONS
        for phrase in contrasts.phrases(contrasts.load(home.domain(question), {}))
    ]
    return out | represent.embedding_jobs({}, prompts)


def write_jobs(home: Home, path) -> int:
    jobs = vector_jobs(home)
    text = json.dumps(jobs, indent=0, ensure_ascii=False)
    atomic_publish(path, text.encode(), fsync=False, mode=0o600)
    return len(jobs)
