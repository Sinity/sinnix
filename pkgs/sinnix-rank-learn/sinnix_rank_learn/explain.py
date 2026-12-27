"""Explanations in words, kept apart from what was observed.

A sparse model over named properties approximates the choices. A property is
reported only if it keeps being selected on random halves of the choices. What
the best model still gets wrong is searched for properties the sparse model
lacks. Both yield hypotheses; only new choices can test them.
"""

from __future__ import annotations

import numpy as np

from .evaluate import wilson
from .model import logistic
from .observed import Choice


def differences(
    table: np.ndarray, index: dict[str, int], data: list[Choice]
) -> np.ndarray:
    """How far apart the two items of each choice are in every property. A
    choice says nothing (0) about a property one of its items has no value for."""
    left = [index[c.left] for c in data]
    right = [index[c.right] for c in data]
    return np.nan_to_num(table[left] - table[right])


def sparse_fit(x, y, weight, penalty: float, steps: int = 300) -> np.ndarray:
    """L1-penalized logistic weights by accelerated proximal gradient."""
    n = weight.sum()
    step = 4 * n / max(np.linalg.norm(x * np.sqrt(weight)[:, None], 2) ** 2, 1e-12)
    w = z = np.zeros(x.shape[1])
    t = 1.0
    for _ in range(steps):
        slope = x.T @ (weight * (logistic(x @ z) - y)) / n
        new = z - step * slope
        new = np.sign(new) * np.maximum(np.abs(new) - step * penalty, 0)
        t_new = (1 + np.sqrt(1 + 4 * t * t)) / 2
        z = new + (t - 1) / t_new * (new - w)
        if np.abs(new - w).max() < 1e-6:
            return new
        w, t = new, t_new
    return w


def _penalty(x, y, weight, wanted: int) -> float:
    """The largest penalty that still keeps about `wanted` properties."""
    top = np.abs(x.T @ (weight * (0.5 - y))).max() / weight.sum()
    for share in np.geomspace(0.95, 0.03, 18):
        if (sparse_fit(x, y, weight, top * share, 120) != 0).sum() >= wanted:
            return float(top * share)
    return float(top * 0.03)


def stable_properties(
    names, table, index, data, *, wanted=6, halves=60, seed=0
) -> list[dict]:
    """Properties by how often random halves of the choices select them."""
    if len(data) < 20 or not names:
        return []
    x = differences(table, index, data)
    y = np.array([c.picked_left for c in data])
    weight = np.array([c.weight for c in data])
    penalty = _penalty(x, y, weight, wanted)
    rng = np.random.default_rng(seed)
    chosen = np.zeros(len(names))
    signs = np.zeros(len(names))
    for _ in range(halves):
        half = rng.permutation(len(data))[: len(data) // 2]
        w = sparse_fit(x[half], y[half], weight[half], penalty, 120)
        chosen += w != 0
        signs += np.sign(w)
    full = sparse_fit(x, y, weight, penalty)
    out = []
    # The most often selected first; between equals, the stronger effect.
    for k in np.lexsort((-np.abs(full), -chosen)):
        if chosen[k] < 0.5 * halves or not full[k]:
            continue
        out.append(
            {
                "property": names[k],
                "weight": round(float(full[k]), 3),
                "selected_in": round(float(chosen[k] / halves), 2),
                "same_sign": round(float(abs(signs[k]) / chosen[k]), 2),
            }
        )
    return out


def on_unseen(
    names, table, index, data, blocks, wanted=6, least=1.0
) -> tuple[np.ndarray, dict[str, dict]]:
    """The sparse model on blocks it was not fitted to, as in `evaluate`: its
    chances, and for every property how often the picks went the way it said.

    Neither the property nor its direction was chosen with the choices that
    are counted for it.
    """
    x = differences(table, index, data)
    y = np.array([c.picked_left for c in data])
    weight = np.array([c.weight for c in data])
    pairs = [frozenset((blocks[c.left], blocks[c.right])) for c in data]
    out = np.full(len(data), np.nan)
    tried, right = np.zeros(len(names)), np.zeros(len(names))
    for held in sorted(set(pairs), key=sorted):
        inside = np.array([pair == held for pair in pairs])
        apart = np.array([not pair & held for pair in pairs])
        if apart.sum() < 10:
            continue
        penalty = _penalty(x[apart], y[apart], weight[apart], wanted)
        w = sparse_fit(x[apart], y[apart], weight[apart], penalty)
        out[inside] = logistic(x[inside] @ w)
        clear = (np.abs(x[inside]) >= least) & (y[inside] != 0.5)[:, None] & (w != 0)
        agrees = np.sign(x[inside]) * np.sign(w) == np.sign(y[inside] - 0.5)[:, None]
        tried += clear.sum(0)
        right += (clear & agrees).sum(0)
    return out, {
        names[k]: {
            "choices": int(tried[k]),
            "as_predicted": int(right[k]),
            "share_interval": wilson(right[k], tried[k]),
        }
        for k in np.flatnonzero(tried)
    }


def evidence_for(name, names, table, index, data, sign, least=1.0, show=4) -> dict:
    """Counted choices whose two items clearly differ in one property."""
    gap = differences(table, index, data)[:, names.index(name)]
    clear = [
        k
        for k in range(len(data))
        if abs(gap[k]) >= least and data[k].picked_left != 0.5
    ]
    agrees = [k for k in clear if (gap[k] * sign > 0) == (data[k].picked_left == 1)]
    against = [k for k in clear if k not in set(agrees)]

    def cases(group):
        shown, used = [], set()
        for k in sorted(group, key=lambda k: -abs(gap[k])):
            # One striking item would otherwise fill every example.
            if len(shown) < show and not data[k].pair & used:
                used |= data[k].pair
                shown.append(
                    {
                        "choice": data[k].id,
                        "picked": data[k].winner,
                        "over": next(iter(data[k].pair - {data[k].winner})),
                    }
                )
        return shown

    return {
        "clear_differences": len(clear),
        "in_that_direction": len(agrees),
        "share_interval": wilson(len(agrees), len(clear)),
        "examples": cases(agrees),
        "counterexamples": cases(against),
    }


def beyond_chance(names, table, index, data, *, least=1.0, seed=0, rounds=1000):
    """Properties whose count of picks is more than luck, the search included.

    Among many properties one always looks good. So each count is held against
    the best count of any property when the same answers are given at random.
    """
    gap = differences(table, index, data)
    side = np.sign(gap) * (np.abs(gap) >= least)
    picked = np.sign([c.picked_left - 0.5 for c in data])
    cases = (np.abs(side) * np.abs(picked)[:, None]).sum(0)
    enough = cases >= 8
    if not enough.any():
        return {}
    side = side[:, enough] / np.sqrt(cases[enough])
    # A pick among several makes several rows, which are right or wrong together.
    judgment = np.unique([c.id for c in data], return_inverse=True)[1]
    flips = np.random.default_rng(seed).choice([-1.0, 1.0], (rounds, max(judgment) + 1))
    flips = flips[:, judgment]
    luck = np.quantile(np.abs((flips * picked) @ side).max(1), 0.95)
    lean = picked @ side
    kept = [name for name, k in zip(names, enough, strict=True) if k]
    return {
        n: int(np.sign(z)) for n, z in zip(kept, lean, strict=True) if abs(z) > luck
    }


def missed(names, table, index, data, chance, exclude, seed=0, rounds=500) -> dict:
    """What the model's errors on unseen families have in common, if anything.

    Many properties are tried, so each is held against the strongest one that
    turns up when the errors are given random signs.
    """
    known = ~np.isnan(chance)
    data = [c for c, k in zip(data, known, strict=True) if k]
    if len(data) < 30:
        return {"scored": len(data), "surprises": [], "properties": []}
    y = np.array([c.picked_left for c in data])
    error = y - chance[known]
    order = np.argsort(-np.abs(error))[:8]
    surprises = [
        {
            "choice": data[k].id,
            "picked": data[k].winner,
            "over": next(iter(data[k].pair - {data[k].winner})),
            "chance_given": round(
                float(chance[known][k] if y[k] == 1 else 1 - chance[known][k]), 2
            ),
        }
        for k in order
        if y[k] != 0.5
    ]
    out = {"scored": len(data), "surprises": surprises, "properties": []}
    if not names:
        return out
    x = differences(table, index, data)
    x = x / np.maximum(np.sqrt((x**2).mean(0)), 1e-9)
    pull = x.T @ error / np.sqrt((error**2).sum())
    flips = np.random.default_rng(seed).choice([-1.0, 1.0], (rounds, len(data)))
    chance_max = np.abs((flips * error) @ x).max(1) / np.sqrt((error**2).sum())
    for k in np.argsort(-np.abs(pull))[:5]:
        p = float((1 + (chance_max >= abs(pull[k])).sum()) / (rounds + 1))
        if names[k] not in exclude and p < 0.1:
            out["properties"].append(
                {
                    "property": names[k],
                    "direction": int(np.sign(pull[k])),
                    "chance_of_seeing_this": round(p, 3),
                }
            )
    return out
