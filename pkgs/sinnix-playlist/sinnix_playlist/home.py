"""Where one playlist's private things live, and what is asked about it.

`<ranking root>/<name>/` holds the readings, thumbnails, plans and one
preference domain per question. The playlist's address is in there too and
nowhere in the source.
"""

from __future__ import annotations

import json
import os
import re
from importlib import resources
from pathlib import Path

from rank_core.store import domain_path
from sinnix_lib.atomic import atomic_publish
from sinnix_rank_learn.criteria import Place, worded

from .inventory import Inventory
from .reorder import Book

#: Three questions, because the answers differ: a fine song can have a dull
#: video. Each one is a domain with its own evidence.
QUESTIONS = {
    "replay": "Which would you rather watch again, the whole video?",
    "song": "Which song do you like more, whatever the video shows?",
    "visuals": "Which video is better to look at, whatever it sounds like?",
}
SETTINGS = {
    "noun": "video",
    # A thumbnail does not say what a video is.
    "captions": True,
    "unknown": True,
    "cover": 6,
    # One playlist has one order, so any two videos may be compared.
    "across": True,
    "separate": True,
    "hold_out": ["family", "creator"],
    # What can sway an answer without being a taste in sound or picture.
    "controls": ["creator", "version", "exposure"],
    # Versions are stated. Vectors of titles would join all songs of a maker.
    "near_copies": False,
}


#: Which inputs' matched prompts a question is explained with. A song is not
#: explained by its pictures, although the model may use them.
ASKED_OF = {
    "replay": {"sound", "thumbnail", "frames", "motion"},
    "song": {"sound"},
    "visuals": {"thumbnail", "frames", "motion"},
}


def matched_prompts(question: str) -> list[dict]:
    """This package's prompts for sound and movement, and the learner's own for
    pictures. The names of those stay, so that domains can be compared."""
    here = resources.files(__package__).joinpath("contrasts.json")
    learner = resources.files("sinnix_rank_learn").joinpath("picture_contrasts.json")
    rows = json.loads(here.read_text())
    for row in json.loads(learner.read_text()):
        rows.append(row | {"inputs": ["thumbnail"]})
        measured = row.get("measured")
        rows.append(
            row
            | {"inputs": ["frames"]}
            | ({"measured": f"{measured} of the video"} if measured else {})
        )
    out = []
    for row in rows:
        inputs = [i for i in row["inputs"] if i in ASKED_OF[question]]
        if inputs:
            out.append(row | {"inputs": inputs})
    return out


def ranking_root() -> Path:
    return Path(os.environ.get("SINNIX_RANK_ROOT", "/realm/activity/shared/ranking"))


def state_root() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(base) / "sinnix/playlist"


def playlist_id(text: str) -> str:
    """The ID from an address or the ID itself."""
    found = re.search(r"[?&]list=([\w-]+)", text)
    value = found.group(1) if found else text
    if not re.fullmatch(r"[\w-]{10,64}", value):
        raise ValueError("that is neither a playlist ID nor a playlist address")
    return value


class Home:
    def __init__(self, name: str):
        self.name = name
        self.path = domain_path(ranking_root(), name)
        self.config_file = self.path / "playlist.json"
        self.inventory = Inventory(self.path)
        self.book = Book(self.path / "plans", state_root())
        self.vectors = self.path / "vectors"
        self.windows = self.path / "windows"
        self.exposure_file = self.path / "exposure.json"
        self.token_file = state_root() / f"{name.replace('/', '-')}.json"

    @property
    def exists(self) -> bool:
        return self.config_file.is_file()

    @property
    def config(self) -> dict:
        if not self.exists:
            raise ValueError(
                f"no playlist {self.name!r} yet: sinnix-playlist setup PLAYLIST"
            )
        return json.loads(self.config_file.read_text())

    @property
    def playlist(self) -> str:
        return self.config["playlist"]

    def configure(self, **given) -> dict:
        """Keep what is given and prepare a domain for each question."""
        row = self.config if self.exists else {}
        given = {k: v for k, v in given.items() if v is not None}
        if row and given.get("playlist", row["playlist"]) != row["playlist"]:
            raise ValueError(
                f"{self.name!r} is about another playlist already; use another --name"
            )
        row |= given
        self.path.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.vectors.mkdir(exist_ok=True)
        _publish(self.config_file, row)
        for question, words in QUESTIONS.items():
            folder = self.domain(question)
            (folder / "derived").mkdir(parents=True, exist_ok=True)
            link = folder / "derived/vectors"
            if not link.is_symlink():
                link.symlink_to("../../vectors")
            _publish(folder / "domain.json", {"question": words} | SETTINGS)
            _publish(folder / "contrasts.json", matched_prompts(question))
            _publish(folder / "concepts.json", [])
        return row

    def domain(self, question: str) -> Path:
        return self.path / question

    @property
    def criteria(self) -> Place:
        """Where questions in other words go. Their items are those of the
        first question, which every refresh keeps up to date."""
        return Place(f"{self.name}/asked", self.path / "asked", self.domain("replay"))

    def asked(self, question: str, criterion: str | None) -> tuple[str, Path, str]:
        """Name, folder and words of a question, without making anything."""
        if criterion is None:
            folder = self.domain(question)
            return f"{self.name}/{question}", folder, QUESTIONS[question]
        folder = self.criteria.folder(criterion)
        return self.criteria.name(folder), folder, worded(criterion)


def _publish(path: Path, row) -> None:
    text = json.dumps(row, indent=1, ensure_ascii=False) + "\n"
    if not path.is_file() or path.read_text() != text:
        atomic_publish(path, text.encode(), fsync=True, mode=0o600)


def known_homes() -> list[str]:
    root = ranking_root()
    return sorted(
        str(p.parent.relative_to(root)) for p in root.glob("**/playlist.json")
    )
