"""Append-only comparisons + items store, one directory per ranking domain.

Adapted from an earlier ranker store (append-only comparisons.jsonl with
tombstone deletes) and generalized: items are opaque {id, label, meta} instead
of Stash scenes, and comparisons carry the doc's generic schema (kind, set,
winner, weight, context) instead of ranker-4wise's user4/pair split.

Comparisons are raw behavioral capture data (estate no-retention-limits
doctrine) -- never pruned, only tombstoned by an explicit delete record so
undo/audit stays possible. Derived fits belong elsewhere (a separate
directory), never mixed into this file, so a full refit from raw comparisons
is always reproducible.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from sinnix_lib.files import open_regular
from sinnix_lib.ledger import append_jsonl, utc_ts

VALID_KINDS = {"pair", "choice-set", "skip", "incomparable", "unknown"}


def domain_path(root: str | Path, domain: str) -> Path:
    """Resolve a named domain without escaping its configured capture root."""
    relative = Path(domain)
    if not domain or relative.is_absolute() or ".." in relative.parts:
        raise ValueError(
            "domain must be a relative path inside the ranking capture root"
        )
    root = Path(root).resolve()
    target = (root / relative).resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError("domain must resolve inside the ranking capture root")
    return target


@dataclass
class LogReplay:
    """An append-only judgment log, replayed.

    `live` is what a fit may use. `seen_ids` is every record id the file has
    ever carried, tombstoned ones included, and is what a drain must dedup
    against: a record the operator undid is still one this log has seen, and
    deduping against `live` re-imports it on every drain.
    """

    live: list[dict] = field(default_factory=list)
    seen_ids: set[str] = field(default_factory=set)
    tombstoned: set[str] = field(default_factory=set)


def _read_records(path: Path):
    """Read strict JSONL; only an absent ledger denotes no evidence yet."""
    try:
        with open_regular(path, "r") as handle:
            for line in handle:
                if line.strip():
                    yield json.loads(line)
    except FileNotFoundError:
        try:
            path.lstat()
        except FileNotFoundError:
            return
        # A retained link with an absent target is unavailable, not empty.
        raise


def read_log(path: str | Path) -> LogReplay:
    path = Path(path)
    rows: list[dict] = []
    undos: list[dict] = []
    replay = LogReplay()
    for rec in _read_records(path):
        if "delete" in rec:
            undos.append(rec)
        else:
            rows.append(rec)
            replay.seen_ids.add(rec.get("id"))
    # An undo can itself be undone, which restores the judgment. Only undos are
    # read newest first: a judgment stays undone wherever its undo sits, since
    # a retry can append the same judgment again after it.
    revoked: set[str] = set()
    for rec in reversed(undos):
        if rec.get("id") not in revoked:
            revoked.add(rec["delete"])
    replay.tombstoned = revoked - {rec.get("id") for rec in undos}
    replay.live = [r for r in rows if r.get("id") not in replay.tombstoned]
    return replay


def append_log(path: str | Path, record: dict) -> str:
    """One record appended, with the id and timestamp every log entry carries."""
    path = Path(path)
    record.setdefault("id", str(uuid.uuid4()))
    record.setdefault("at", utc_ts())
    append_jsonl(path, record, fsync=True)
    return record["id"]


@dataclass
class Comparison:
    id: str
    at: str
    kind: str
    set: list[str]
    winner: str | None = None
    weight: float = 1.0
    context: str | None = None
    #: How the question came about: session, surface, question text, why this
    #: set was chosen, the judgment it repeats. `set` is the order shown, so
    #: its first member was on the left. The fit never reads this.
    provenance: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict) -> "Comparison":
        return cls(
            id=d["id"],
            at=d["at"],
            kind=d["kind"],
            set=[str(x) for x in d["set"]],
            winner=(str(d["winner"]) if d.get("winner") is not None else None),
            weight=float(d.get("weight", 1.0)),
            context=d.get("context"),
            provenance=d.get("provenance") or {},
        )

    def to_dict(self) -> dict:
        record = {
            "id": self.id,
            "at": self.at,
            "kind": self.kind,
            "set": self.set,
            "winner": self.winner,
            "weight": self.weight,
            "context": self.context,
        }
        return record | ({"provenance": self.provenance} if self.provenance else {})


@dataclass
class Item:
    id: str
    label: str
    meta: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict) -> "Item":
        return cls(
            id=str(d["id"]),
            label=d.get("label", str(d["id"])),
            meta=d.get("meta", {}) or {},
        )

    def to_dict(self) -> dict:
        return {"id": self.id, "label": self.label, "meta": self.meta}


class Store:
    """One domain's comparisons.jsonl (append-only + tombstones) + items.jsonl
    (append-only registry, last write per id wins on replay)."""

    def __init__(self, domain_dir: str | Path):
        self.domain_dir = Path(domain_dir)
        self.comparisons_path = self.domain_dir / "comparisons.jsonl"
        self.items_path = self.domain_dir / "items.jsonl"

    # -- items -------------------------------------------------------------
    def load_items(self) -> dict[str, Item]:
        items: dict[str, Item] = {}
        for rec in _read_records(self.items_path):
            items[str(rec["id"])] = Item.from_dict(rec)
        return items

    def add_items(self, items: list[Item]) -> int:
        if not items:
            return 0
        for item in items:
            append_jsonl(self.items_path, item.to_dict(), fsync=True)
        return len(items)

    # -- comparisons ---------------------------------------------------------
    def load_comparisons(self) -> list[Comparison]:
        return [
            Comparison.from_dict(rec) for rec in read_log(self.comparisons_path).live
        ]

    def _append_raw(self, record: dict) -> str:
        return append_log(self.comparisons_path, record)

    def record_comparison(
        self,
        set_ids: list[str],
        winner: str | None,
        kind: str = "pair",
        weight: float = 1.0,
        context: str | None = None,
        provenance: dict | None = None,
    ) -> str:
        if kind not in VALID_KINDS:
            raise ValueError(f"unknown comparison kind: {kind!r}")
        return self._append_raw(
            {
                "kind": kind,
                "set": [str(x) for x in set_ids],
                "winner": (str(winner) if winner is not None else None),
                "weight": weight,
                "context": context,
            }
            | ({"provenance": provenance} if provenance else {})
        )

    def undo(self, record_id: str) -> str:
        """Undo a judgment, or an earlier undo; returns the undo's own id."""
        return self._append_raw({"delete": record_id})
