"""Which entries are versions of one song, judged from titles alone.

Uploaders wrap a song's name in words that say nothing about it. Which words
those are differs per playlist, so parts of a title that many other videos
carry too are set aside along with the usual ones. Two videos count as versions
only if the same channel made both: different songs often share a name.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict

#: Parts made only of these words, or naming a version, are not the name.
USUAL = re.compile(
    r"\b(official|music video|lyrics?|visuali[sz]er|remaster(ed)?|extended|"
    r"full (video|version)|(hd|hq|4k|8k)|audio|video|clip|m/?v|live|cover|"
    r"remix|mix|edit|cut|version|acoustic|instrumental|feat|ft|featuring|with)\b"
)
VERSION = re.compile(
    r"\b(live|cover|remix|remaster(?:ed)?|extended|acoustic|instrumental|"
    r"director'?s cut|lyrics?|visuali[sz]er|[\w']+ (?:edit|version|mix))\b"
)
#: A part this many videos share is a label, not a name.
COMMON = 3


def plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").casefold().replace("’", "'")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^\w' ]+", " ", text).strip()


def channel(name: str | None) -> str:
    """The maker, with YouTube's automatic "Name - Topic" channels joined."""
    return re.sub(r"\s+", " ", plain(re.sub(r" - Topic$", "", name or "")))


def parts(title: str) -> list[tuple[str, bool]]:
    """A title cut at separators and brackets, tags removed. The flag says
    whether a part stood in brackets."""
    title = " " + re.sub(r"#\w+", " ", title or "") + " "
    # A bracket inside a word, as in "f(x)", does not start an aside.
    title = re.sub(r"(?<=\w)[(\[](\w+)[)\]]", r" \1", title)
    out, depth = [], 0
    for piece in re.split(r"(\s[-–—|·×•]+\s|\s[-–—|]|[-–—|]\s|[()\[\]{}|]|: )", title):
        text = re.sub(r"\s+", " ", plain(piece))
        if piece and piece in "([{":
            depth += 1
        elif piece and piece in ")]}":
            depth = max(0, depth - 1)
        elif text:
            out.append((text, depth > 0))
    return out


def names(videos: dict[str, dict]) -> dict[str, str]:
    """The song's own name for every video that has a title."""
    split = {v: parts(row.get("title") or "") for v, row in videos.items()}
    maker = {v: channel(row.get("channel")) for v, row in videos.items()}
    users = defaultdict(list)
    for video, row in split.items():
        for part in {text for text, _ in row}:
            users[part].append(video)
    # What many makers write is a label.
    labels = {
        part
        for part, rows in users.items()
        if len(rows) >= COMMON and len({maker[v] for v in rows}) > 1
    }

    def own(video, without=frozenset()):
        return [
            (text, inside)
            for text, inside in split[video]
            if text != maker[video]
            and text not in labels
            and text not in without
            and not USUAL.search(text)
        ]

    # So is what one maker puts in front of a name every time: "ACT - Song".
    leading = defaultdict(list)
    for video in split:
        if row := own(video):
            leading[maker[video], row[0][0]].append(video)
    prefixes = {
        key
        for key, rows in leading.items()
        if len(rows) > 1
        and all(any(not inside for _, inside in own(v)[1:]) for v in rows)
    }
    out = {}
    for video, row in split.items():
        mine = own(video, {text for who, text in prefixes if who == maker[video]})
        named = mine or own(video) or [p for p in row if p[0] != maker[video]] or row
        if named:
            out[video] = named[0][0]
    return out


def versions(videos: dict[str, dict]) -> dict[str, str]:
    """A family name per video; videos of one family are the same song."""
    named = names(videos)
    out = {}
    for video, row in videos.items():
        name = named.get(video)
        maker = channel(row.get("channel"))
        out[video] = f"{maker}/{name}" if name and maker else f"video/{video}"
    return out


def shared_names(videos: dict[str, dict]) -> dict[str, list[str]]:
    """Names that several makers use: for a person to look at, never joined."""
    groups = defaultdict(list)
    for video, name in names(videos).items():
        groups[name].append(video)
    return {
        name: rows
        for name, rows in groups.items()
        if len({channel(videos[v].get("channel")) for v in rows}) > 1
    }


def kind(title: str) -> str | None:
    """The version a title says it is."""
    found = VERSION.search(plain(title))
    return found.group(1) if found else None
