"""Stated guesses about a preference, tested only on choices made afterwards.

The log is append-only and sits beside the choices. A hypothesis names every
choice it was made from; none of those can count for or against it. The number
of test questions is fixed when it is stated, and no result is read before.
"""

from __future__ import annotations

import json
import math
import uuid
from pathlib import Path

import numpy as np
from sinnix_lib.ledger import append_jsonl, utc_ts

from .evaluate import wilson
from .observed import Choice

PLANNED = 14
MOST_OPEN = 3


def path_in(domain_dir: Path) -> Path:
    return domain_dir / "hypotheses.jsonl"


def load(domain_dir: Path) -> list[dict]:
    path = path_in(domain_dir)
    rows = (
        [json.loads(x) for x in path.read_text().splitlines() if x]
        if path.exists()
        else []
    )
    retired = {row["retire"]: row["at"] for row in rows if "retire" in row}
    return [
        row | {"retired": retired.get(row["id"])} for row in rows if "retire" not in row
    ]


def state(
    domain_dir: Path,
    prop: str,
    direction: int,
    data: list[Choice],
    proposed_by: str,
    planned: int = PLANNED,
    noun: str = "item",
) -> dict:
    if direction not in (-1, 1):
        raise ValueError("a hypothesis says more (1) or less (-1)")
    row = {
        "v": 1,
        "kind": "hypothesis",
        "id": str(uuid.uuid4()),
        "at": utc_ts(),
        "statement": f"Between {noun}s that are otherwise alike, the one with "
        f"{'more' if direction > 0 else 'less'} “{prop}” is picked more often.",
        "property": prop,
        "direction": direction,
        "proposed_by": proposed_by,
        "made_from": sorted({c.id for c in data}),
        "planned": planned,
    }
    append_jsonl(path_in(domain_dir), row)
    return row


def retire(domain_dir: Path, hypothesis_id: str) -> None:
    if hypothesis_id not in {row["id"] for row in load(domain_dir)}:
        raise ValueError(f"no hypothesis {hypothesis_id!r}")
    append_jsonl(path_in(domain_dir), {"retire": hypothesis_id, "at": utc_ts()})


def _more_likely_than_not(hits: int, n: int) -> float:
    """Posterior chance that the true share is over one half (flat prior)."""
    return sum(math.comb(n + 1, k) for k in range(hits + 1)) / 2 ** (n + 1)


def test(
    row: dict, level: np.ndarray | None, index: dict[str, int], data: list[Choice]
) -> dict:
    """The result so far, from probes that the hypothesis was not made from."""
    base = {
        k: row[k]
        for k in ("id", "statement", "property", "direction", "planned", "proposed_by")
    }
    base |= {
        "made_from_choices": len(row["made_from"]),
        "made_from": row["made_from"],
        "retired": bool(row.get("retired")),
    }
    if level is None:
        return base | {"status": "property not available", "answers": 0}
    used = set(row["made_from"])
    probes = [c for c in data if c.hypothesis == row["id"] and c.id not in used][
        : row["planned"]
    ]
    gaps = {c.id: level[index[c.left]] - level[index[c.right]] for c in probes}
    # A probe whose items have lost their value says nothing either way.
    decided = [c for c in probes if c.picked_left != 0.5 and not np.isnan(gaps[c.id])]
    hits = sum(
        bool(gaps[c.id] * row["direction"] > 0) == (c.picked_left == 1) for c in decided
    )
    out = base | {
        "answers": len(probes),
        "tested_on": [c.id for c in probes],
        "for": hits,
        "against": len(decided) - hits,
        "ties": sum(c.picked_left == 0.5 for c in probes),
        "share_interval": wilson(hits, len(decided)),
    }
    if len(probes) < row["planned"]:
        return out | {"status": "being tested"}
    belief = _more_likely_than_not(hits, len(decided))
    status = (
        "held up"
        if belief >= 0.95
        else "contradicted"
        if belief <= 0.05
        else "undecided"
    )
    return out | {"status": status, "chance_true": round(belief, 3)}
