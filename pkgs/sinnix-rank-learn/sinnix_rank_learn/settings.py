"""What a domain says about itself in `domain.json`. All of it is optional."""

from __future__ import annotations

import json
from dataclasses import dataclass, fields
from pathlib import Path

QUESTION = "Which do you prefer?"


@dataclass(frozen=True)
class Settings:
    question: str = QUESTION
    #: The question is about some quality, not about which item is preferred.
    criterion: bool = False
    #: What one item is called; pictures are recognized without it.
    noun: str | None = None
    #: Show title, maker and link under a picture. Off, because they can sway
    #: a pick; on, where the picture alone does not say what the item is.
    captions: bool = False
    #: Let the person say that they do not know an item.
    unknown: bool = False
    #: Start by showing every item once, this many at a time (0: no).
    cover: int = 0
    #: Compare across blocks, so that one order covers all items.
    across: bool = False
    #: Treat facts, and measured pictures as inputs of their own.
    separate: bool = False
    #: Groupings to hold out, the first one leading: "family", "creator".
    hold_out: tuple[str, ...] = ("family",)
    #: Item fields that can sway a pick without being a taste, such as how well
    #: something is known. Allowed for beside everything else, never explained.
    controls: tuple[str, ...] = ()
    #: Whether close vectors also make a family. Not where close means a similar
    #: title: songs by one maker would become versions of each other.
    near_copies: bool = True


def load(domain_dir: Path) -> Settings:
    path = Path(domain_dir) / "domain.json"
    row = json.loads(path.read_text()) if path.exists() else {}
    known = {f.name for f in fields(Settings)}
    row = {k: tuple(v) if isinstance(v, list) else v for k, v in row.items()}
    return Settings(**{k: v for k, v in row.items() if k in known})
