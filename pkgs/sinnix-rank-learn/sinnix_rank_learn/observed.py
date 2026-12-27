"""Recorded choices as the learner reads them, and as others may cite them.

A choice is what a person did: which of two items they picked, on which side
it stood and why the question was asked. Nothing computed is in here.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from rank_core import Comparison, Item


def content_id(item: Item) -> str:
    """What an item's vectors and measurements are filed under: the id it
    states, for things that stay the same when their text changes, or else the
    hash of its content."""
    return str(item.meta.get("content_id") or content_hash(item))


def content_hash(item: Item) -> str:
    """The hash that names an item's content: its file, or its text."""
    recorded = item.meta.get("sha256")
    if recorded:
        return str(recorded)
    stem = Path(str(item.meta.get("image") or "")).stem
    if re.fullmatch(r"[0-9a-f]{64}", stem):
        return stem
    text = item.label + "\n" + str(item.meta.get("description") or "")
    return hashlib.sha256(text.encode()).hexdigest()


def cite(item: Item) -> str:
    """How records and reports name an item: by content, never by path or label."""
    return f"sha256:{content_hash(item)}"


@dataclass(frozen=True)
class Choice:
    id: str
    at: str
    left: str
    right: str
    #: 1 the left item was picked, 0 the right one, 0.5 a tie.
    picked_left: float
    weight: float = 1.0
    #: False when the record does not say where the items stood.
    sided: bool = True
    arm: str = "unknown"
    session: str | None = None
    repeat_of: str | None = None
    hypothesis: str | None = None

    @property
    def pair(self) -> frozenset[str]:
        return frozenset((self.left, self.right))

    @property
    def winner(self) -> str | None:
        return {1.0: self.left, 0.0: self.right}.get(self.picked_left)


def choices(items: dict[str, Item], comparisons: list[Comparison]) -> list[Choice]:
    """Usable judgments about registered items, oldest first.

    A pick among more than two says the picked item beat each of the others.
    Those pairs share the weight of the one judgment they come from.
    """
    out = []
    for c in comparisons:
        members = [m for m in c.set if m in items]
        if c.kind not in ("pair", "choice-set") or len(set(members)) != len(members):
            continue
        origin = c.provenance or {}
        common = {
            "at": c.at,
            "arm": origin.get("arm", "unknown"),
            "session": origin.get("session") or c.context,
            "repeat_of": origin.get("repeat_of"),
            "hypothesis": origin.get("hypothesis"),
        }
        if len(members) == 2 and len(c.set) == 2:
            value = 0.5 if c.winner is None else float(c.winner == members[0])
            if c.winner is None or c.winner in members:
                out.append(
                    Choice(
                        c.id,
                        left=members[0],
                        right=members[1],
                        picked_left=value,
                        weight=c.weight,
                        **common,
                    )
                )
        elif len(members) >= 2 and c.winner in members:
            others = [m for m in members if m != c.winner]
            for other in others:
                out.append(
                    Choice(
                        c.id,
                        left=c.winner,
                        right=other,
                        picked_left=1.0,
                        weight=c.weight / len(others),
                        sided=False,
                        **common,
                    )
                )
    return sorted(out, key=lambda choice: choice.at)


def grouped(keys: list[list]) -> list[int]:
    """For every row the first row it belongs with: rows that share a key, or
    are linked through others that do."""
    first = list(range(len(keys)))

    def root(i):
        while first[i] != i:
            first[i] = first[first[i]]
            i = first[i]
        return i

    holder: dict = {}
    for i, row in enumerate(keys):
        for key in row:
            a, b = sorted((root(i), root(holder.setdefault(key, i))))
            first[b] = a
    return [root(i) for i in range(len(keys))]


def digest(ids) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()


def export(
    domain: str, items: dict[str, Item], raw: list[dict], question: str
) -> list[dict]:
    """Observed records for a reader outside this store, undos included.

    Items are named by content hash. The hash of a short text can be guessed,
    so the records are as personal as the choices. `n` is the place in the log,
    since several choices can share a second.
    """

    def name(item_id: str) -> str:
        return cite(items.get(item_id) or Item(id=item_id, label=item_id))

    out = []
    for n, record in enumerate(raw, 1):
        if "delete" in record:
            out.append(
                {
                    "v": 1,
                    "n": n,
                    "kind": "observed",
                    "type": "undo",
                    "id": record["id"],
                    "at": record["at"],
                    "undoes": record["delete"],
                }
            )
            continue
        origin = record.get("provenance") or {}
        members, winner = record.get("set", []), record.get("winner")
        if record.get("kind") in ("skip", "incomparable"):
            answer = record["kind"]
        elif record.get("kind") == "unknown":
            answer = {"not_known": [name(i) for i in origin.get("unknown", [])]}
        elif winner is None:
            answer = "tie"
        elif len(members) == 2 and winner in members:
            answer = ("left", "right")[members.index(winner)]
        else:
            answer = {"picked": name(winner)}
        stated = [
            items[m].meta.get("content_id") if m in items else None for m in members
        ]
        out.append(
            ({"shown_as": stated} if any(stated) else {})
            | {
                "v": 1,
                "n": n,
                "kind": "observed",
                "type": "choice",
                "id": record["id"],
                "at": record["at"],
                "domain": domain,
                "question": origin.get("question") or question,
                "shown": [name(m) for m in members],
                "answer": answer,
                "session": origin.get("session") or record.get("context"),
                "asked_because": origin.get("arm"),
                "repeats": origin.get("repeat_of"),
                "surface": origin.get("surface"),
            }
        )
    return out
