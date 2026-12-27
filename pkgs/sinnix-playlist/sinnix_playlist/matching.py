"""Does the shared space connect what is heard with what is seen?

If a model trained on one kind of input is to say anything about another, the
two kinds must meet in the vectors. That can be tested without a single
preference: the sound of ten seconds should be nearer to its own pictures than
to other ones. Chance is measured by dealing the partners out again.
"""

from __future__ import annotations

from itertools import permutations

import numpy as np
from sinnix_rank_learn.represent import Vectors

ROUNDS = 2000
#: Fewer videos than this say nothing either way.
LEAST = 12


def _unit(rows: np.ndarray) -> np.ndarray:
    # Sounds and pictures sit apart as groups. Without its own mean each kind
    # shows what sets its members apart from each other.
    rows = rows - rows.mean(0)
    return rows / np.maximum(np.linalg.norm(rows, axis=1, keepdims=True), 1e-9)


def _first(near: np.ndarray) -> np.ndarray:
    """For each row, the share of other columns its own column beats."""
    own = near.diagonal()[:, None]
    n = len(near)
    beaten = (near < own).sum(1) + 0.5 * ((near == own).sum(1) - 1)
    return beaten / (n - 1)


def pairing(a: np.ndarray, b: np.ndarray, seed: int = 0) -> dict:
    """How well rows of `a` find their partner among the rows of `b`."""
    near = _unit(a) @ _unit(b).T
    n = len(near)
    score = float(_first(near).mean())
    rng = np.random.default_rng(seed)
    dealt = np.array(
        [float(_first(near[:, rng.permutation(n)]).mean()) for _ in range(ROUNDS)]
    )
    drawn = rng.integers(0, n, (ROUNDS, n))
    low, high = np.quantile(_first(near)[drawn].mean(1), [0.025, 0.975])
    return {
        "score": round(score, 3),
        "interval": [round(float(low), 3), round(float(high), 3)],
        "chance_level": round(float(dealt.mean()), 3),
        "chance_95": round(float(np.quantile(dealt, 0.95)), 3),
        "p": round(float(((dealt >= score).sum() + 1) / (ROUNDS + 1)), 4),
        "first_choice": round(float((near.argmax(1) == np.arange(n)).mean()), 3),
    }


def _mean(ids, rows):
    found = [rows[i] for i in ids if i in rows]
    return np.mean(found, axis=0) if found else None


def between_videos(fragments: dict[str, dict], vectors: Vectors) -> list[dict]:
    """Every pair of inputs, one row per video."""
    slots = sorted({s for parts in fragments.values() for s in parts})
    table = {
        slot: {
            v: row
            for v, parts in fragments.items()
            if (row := _mean(_ids(parts.get(slot)), vectors.rows)) is not None
        }
        for slot in slots
    }
    out = []
    for a, b in permutations(slots, 2):
        both = [v for v in table[a] if v in table[b]]
        row = {"from": a, "to": b, "videos": len(both)}
        if len(both) < LEAST:
            out.append(row | {"status": f"too few videos, needs {LEAST}"})
            continue
        row |= pairing(
            np.stack([table[a][v] for v in both]), np.stack([table[b][v] for v in both])
        )
        out.append(row)
    return out


def within_videos(fragments: dict[str, dict], vectors: Vectors, seed: int = 0) -> dict:
    """Whether a sound finds its own ten seconds among the same video's other
    windows. This is moment by moment, and much harder than telling videos
    apart, which style alone can do."""
    scores = []
    tables = []
    for parts in fragments.values():
        sound, frames = _ids(parts.get("sound")), _ids(parts.get("frames"))
        per = len(frames) // max(len(sound), 1)
        rows = [
            (vectors.rows.get(s), _mean(frames[k * per : (k + 1) * per], vectors.rows))
            for k, s in enumerate(sound)
        ]
        rows = [(a, b) for a, b in rows if a is not None and b is not None]
        if len(rows) >= 3:
            a, b = (np.stack(x) for x in zip(*rows, strict=True))
            near = _unit(a) @ _unit(b).T
            tables.append(near)
            scores.append(float(_first(near).mean()))
    if len(scores) < LEAST:
        return {"videos": len(scores), "status": f"too few videos, needs {LEAST}"}
    rng = np.random.default_rng(seed)
    dealt = np.array(
        [
            np.mean([_first(t[:, rng.permutation(len(t))]).mean() for t in tables])
            for _ in range(ROUNDS // 4)
        ]
    )
    score = float(np.mean(scores))
    return {
        "videos": len(scores),
        "score": round(score, 3),
        "chance_level": round(float(dealt.mean()), 3),
        "chance_95": round(float(np.quantile(dealt, 0.95)), 3),
        "p": round(float(((dealt >= score).sum() + 1) / (len(dealt) + 1)), 4),
    }


def _ids(value) -> list[str]:
    return [value] if isinstance(value, str) else list(value or [])


def lines(name: str, across: list[dict], within: dict) -> list[str]:
    """The result in words, without more than was tested."""
    across = [row for row in across if row["videos"]]
    if not across:
        return [f"{name}: knows only one kind of input, so there is nothing to match"]
    out = [f"{name}"]
    for row in across:
        head = f"  {row['from']} to {row['to']}, {row['videos']} videos: "
        if "status" in row:
            out.append(head + row["status"])
            continue
        found = "finds its partner" if row["p"] < 0.01 else "not better than chance"
        out.append(
            f"{head}nearer than {row['score']:.0%} of the others "
            f"(chance {row['chance_level']:.0%}, {found}, p {row['p']})"
        )
    head = f"  same moment within a video, {within['videos']} videos: "
    out.append(
        head
        + (
            within["status"]
            if "status" in within
            else f"{within['score']:.0%} (chance {within['chance_level']:.0%}, "
            f"p {within['p']})"
        )
    )
    return out
