"""Matched prompts: a property read as the difference of two opposite phrases.

One phrase alone also carries what all phrases share. The difference between
"a calm picture" and "a restless picture" does not. Every contrast is worded
several times. It is used only if its wordings put the items in the same order,
and, where a measurement of the same thing exists, if it follows that.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

import numpy as np

from .represent import Vectors, slug, standardize

#: Agreement between wordings (mean correlation) asked for in any case.
LEAST_AGREEMENT = 0.2
#: Fewer measured items than this do not check anything.
MIN_MEASURED = 20


@dataclass(frozen=True)
class Contrast:
    name: str
    pairs: tuple[tuple[str, str], ...]
    #: The measured feature that should rise with it, if there is one.
    measured: str | None = None
    #: The inputs it can be asked of; all if none is named.
    inputs: tuple[str, ...] = ()


def load(domain_dir: Path, items: dict) -> list[Contrast]:
    """The domain's own `contrasts.json`, else the shipped list for pictures."""
    own = Path(domain_dir) / "contrasts.json"
    if own.exists():
        rows = json.loads(own.read_text())
    elif any(item.meta.get("image") for item in items.values()):
        shipped = resources.files(__package__).joinpath("picture_contrasts.json")
        rows = json.loads(shipped.read_text())
    else:
        return []
    found = [
        Contrast(
            row["name"],
            tuple((more, less) for more, less in row["pairs"]),
            row.get("measured"),
            tuple(row.get("inputs", ())),
        )
        for row in rows
    ]
    for contrast in found:
        if len(contrast.pairs) < 2:
            raise ValueError(f"contrast {contrast.name!r} needs two wordings or more")
    return found


def asked_of(contrasts: list[Contrast], part: str) -> list[Contrast]:
    """The contrasts that can be read from one input."""
    return [c for c in contrasts if not c.inputs or part in c.inputs]


def phrases(contrasts: list[Contrast]) -> list[str]:
    said = (phrase for c in contrasts for pair in c.pairs for phrase in pair)
    return list(dict.fromkeys(said))


def _agreement(alike: np.ndarray) -> float:
    n = len(alike)
    return float((alike.sum() - np.trace(alike)) / (n * (n - 1)))


def _needed(
    alike: np.ndarray, owner: np.ndarray, size: int, tries: int, seed: int
) -> float:
    """The agreement that unrelated wordings reach once in twenty, in the best
    of so many tries.

    Vectors vary most along a few directions, so even phrases with nothing in
    common order the items somewhat alike.
    """
    if len(set(owner)) < 2 * size:
        return LEAST_AGREEMENT
    rng = np.random.default_rng(seed)
    luck = []
    for _ in range(1000):
        groups = rng.choice(np.unique(owner), size, replace=False)
        rows = [int(rng.choice(np.flatnonzero(owner == g))) for g in groups]
        sign = rng.choice([-1.0, 1.0], size)
        luck.append(_agreement(alike[np.ix_(rows, rows)] * np.outer(sign, sign)))
    return max(LEAST_AGREEMENT, float(np.quantile(luck, 1 - 0.05 / tries)))


def _ranks(values: np.ndarray) -> np.ndarray:
    return np.unique(values, return_inverse=True)[1].astype(float)


def _follows(column: np.ndarray, measured: np.ndarray) -> dict | None:
    """Rank correlation with a measurement, and its 95% interval."""
    both = ~np.isnan(measured)
    n = int(both.sum())
    if n < MIN_MEASURED or len(set(measured[both])) < 3:
        return None
    rho = float(np.corrcoef(_ranks(column[both]), _ranks(measured[both]))[0, 1])
    middle, reach = math.atanh(min(max(rho, -0.9999), 0.9999)), 1.96 / math.sqrt(n - 3)
    return {
        "correlation": round(rho, 3),
        "interval": [round(math.tanh(middle + s * reach), 3) for s in (-1, 1)],
        "items": n,
    }


def read(
    contrasts: list[Contrast],
    matrix: np.ndarray,
    known: np.ndarray,
    vectors: Vectors,
    measured: dict[str, np.ndarray] | None = None,
    seed: int = 0,
    tries: int = 1,
) -> tuple[list[str], np.ndarray, dict[str, dict]]:
    """Names and columns of the contrasts that can be read, and all checks.
    `tries` is the number of models the best reading will be picked from.

    An item without this input has no value (NaN) in any column.
    """
    asked = [
        c
        for c in contrasts
        if all(slug(p) in vectors.rows for pair in c.pairs for p in pair)
    ]
    if not asked or known.sum() < 3:
        return [], np.zeros((len(matrix), 0)), {}
    rows = matrix[known].astype(float)
    rows = rows - rows.mean(0)
    owner = np.array([k for k, c in enumerate(asked) for _ in c.pairs])
    away = np.stack(
        [
            vectors.rows[slug(more)].astype(float) - vectors.rows[slug(less)]
            for c in asked
            for more, less in c.pairs
        ]
    )
    leans = standardize(rows @ away.T)
    alike = leans.T @ leans / len(leans)
    needed = {
        n: _needed(alike, owner, n, tries, seed) for n in {len(c.pairs) for c in asked}
    }
    names, columns, checks = [], [], {}
    for k, contrast in enumerate(asked):
        mine = np.flatnonzero(owner == k)
        column = standardize(leans[:, mine].mean(1, keepdims=True))[:, 0]
        agreement = _agreement(alike[np.ix_(mine, mine)])
        check = {
            "wordings": len(mine),
            "agreement": round(agreement, 3),
            "needed": round(needed[len(mine)], 3),
        }
        follows = None
        if measured and contrast.measured in measured:
            follows = _follows(column, measured[contrast.measured][known])
        if follows:
            check["measured"] = {"feature": contrast.measured} | follows
        check["used"] = agreement > needed[len(mine)] and (
            follows is None or follows["interval"][0] > 0
        )
        checks[contrast.name] = check
        if check["used"]:
            full = np.full(len(matrix), np.nan)
            full[known] = column
            names.append(contrast.name)
            columns.append(full)
    table = np.stack(columns, 1) if columns else np.zeros((len(matrix), 0))
    return names, table, checks


def best(readings: dict[str, tuple]) -> tuple[list[str], list[np.ndarray], dict]:
    """Every contrast as read by the model that reads it best.

    One model may hear drums and another voices. Which one is used is settled
    by the checks alone, never by what the person picked.
    """

    def merit(check: dict) -> tuple:
        measured = check.get("measured")
        return (
            check["used"],
            measured["interval"][0] if measured else -1.0,
            check["agreement"] - check["needed"],
        )

    names, columns, checks = [], [], {}
    for name in dict.fromkeys(n for _, _, c in readings.values() for n in c):
        have = {m: c[name] for m, (_, _, c) in readings.items() if name in c}
        model = max(have, key=lambda m: merit(have[m]))
        checks[name] = have[model] | {"read_by": model}
        if have[model]["used"]:
            found, table, _ = readings[model]
            names.append(name)
            columns.append(table[:, found.index(name)])
    return names, columns, checks
