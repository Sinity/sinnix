"""How well a model predicts choices between families it has never seen.

Families of near-related items are assigned to fixed blocks. A choice is
predicted by a model fitted without any choice that touches the block of
either item. Only questions drawn at random give an unbiased score: the others
were picked because they were hard, so they are reported apart.
"""

from __future__ import annotations

import hashlib
import math

import numpy as np

from .model import fit
from .observed import Choice, grouped

BLOCKS = 5
#: Fewer families than this cannot be split into blocks that mean anything.
MIN_FAMILIES = 25
#: Below this many scored choices no claim about skill is made.
MIN_SCORED = 30


def block_of(family: str) -> int:
    return int(hashlib.sha256(family.encode()).hexdigest()[:8], 16) % BLOCKS


def wilson(hits: float, n: float, z: float = 1.96) -> list[float]:
    if n <= 0:
        return [0.0, 1.0]
    p, d = hits / n, 1 + z * z / n
    middle = (p + z * z / (2 * n)) / d
    reach = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(max(0.0, middle - reach), 3), round(min(1.0, middle + reach), 3)]


def losses(chance: np.ndarray, data: list[Choice]) -> np.ndarray:
    """Bits lost per choice; guessing costs exactly 1."""
    y = np.array([c.picked_left for c in data])
    p = np.clip(chance, 1e-6, 1 - 1e-6)
    return -(y * np.log2(p) + (1 - y) * np.log2(1 - p))


def unseen_predictions(
    ids, kernels, data, families, keep=None, strengths=None, either=None
) -> np.ndarray:
    """Chances for every choice from the choices that touch neither of the
    blocks its two items are in.

    `keep(train)` can thin the training choices, for a learning curve. Which
    kernel of each group in `either` is used is settled on those choices too:
    picking it on all of them would flatter the score.
    """
    ids, kernels = _used(ids, kernels, data)
    block = {i: block_of(families[i]) for i in ids}
    pairs = [frozenset((block[c.left], block[c.right])) for c in data]
    out = np.full(len(data), np.nan)
    for held in sorted(set(pairs), key=sorted):
        test = [k for k, pair in enumerate(pairs) if pair == held]
        train = [c for c in data if not held & {block[c.left], block[c.right]}]
        _predict(out, test, train, ids, kernels, data, keep, strengths, either)
    return out


def known_predictions(ids, kernels, data, strengths=None, either=None) -> np.ndarray:
    """Chances for every choice from all choices about other pairs.

    Both items may have been judged before, against others. This is how well
    an order of known items holds, not what is known about new ones.
    """
    ids, kernels = _used(ids, kernels, data)
    fold = [block_of(" ".join(sorted(c.pair))) for c in data]
    out = np.full(len(data), np.nan)
    for b in range(BLOCKS):
        test = [k for k, f in enumerate(fold) if f == b]
        held = {data[k].pair for k in test}
        train = [c for c in data if c.pair not in held]
        _predict(out, test, train, ids, kernels, data, None, strengths, either)
    return out


def _used(ids, kernels, data):
    used = {i for c in data for i in (c.left, c.right)}
    rows = [k for k, i in enumerate(ids) if i in used]
    return [ids[k] for k in rows], {
        name: table[np.ix_(rows, rows)] for name, table in kernels.items()
    }


def _predict(out, test, train, ids, kernels, data, keep, strengths, either) -> None:
    if keep:
        train = keep(train)
    if test and train:
        model = fit(ids, kernels, train, strengths, either)
        out[test] = model.chance(
            [data[k].left for k in test],
            [data[k].right for k in test],
            [data[k].sided for k in test],
        )


def _clusters(data: list[Choice]) -> list[np.ndarray]:
    """Choices about the same two items, or read from one answer, stand or
    fall together."""
    group = np.array(grouped([[c.pair, c.id] for c in data]))
    return [np.flatnonzero(group == g) for g in np.unique(group)]


def interval(values: np.ndarray, data: list[Choice], seed=0, draws=2000) -> list[float]:
    groups = _clusters(data)
    totals = np.array([values[g].sum() for g in groups])
    sizes = np.array([len(g) for g in groups])
    pick = np.random.default_rng(seed).integers(0, len(groups), (draws, len(groups)))
    means = totals[pick].sum(1) / sizes[pick].sum(1)
    return [round(float(q), 3) for q in np.quantile(means, [0.025, 0.975])]


def score(chance: np.ndarray, data: list[Choice]) -> dict:
    known = ~np.isnan(chance)
    data = [c for c, k in zip(data, known, strict=True) if k]
    if not data:
        return {"choices": 0}
    chance = chance[known]
    saved = 1 - losses(chance, data)
    decided = [k for k, c in enumerate(data) if c.picked_left != 0.5]
    hits = sum((chance[k] > 0.5) == (data[k].picked_left == 1) for k in decided)
    return {
        "choices": len(data),
        "answers": len({c.id for c in data}),
        "right": int(hits),
        "of_decided": len(decided),
        "accuracy": round(hits / len(decided), 3) if decided else None,
        "accuracy_interval": wilson(hits, len(decided)),
        "bits_saved": round(float(saved.mean()), 4),
        "bits_saved_interval": interval(saved, data),
    }


def verdict(result: dict) -> str:
    if result.get("answers", 0) < MIN_SCORED:
        return "too few choices"
    return (
        "predicts unseen families"
        if result["bits_saved_interval"][0] > 0
        else "no better than guessing"
    )


def compare(first: np.ndarray, second: np.ndarray, data: list[Choice]) -> dict:
    """Bits per choice the first model saves over the second, same choices."""
    return advantage(losses(first, data), losses(second, data), data)


def advantage(first: np.ndarray, second: np.ndarray, data: list[Choice]) -> dict:
    """The same from bits lost per choice, NaN where one made no prediction."""
    known = ~np.isnan(first) & ~np.isnan(second)
    data = [c for c, k in zip(data, known, strict=True) if k]
    if len({c.id for c in data}) < MIN_SCORED:
        return {"choices": len(data), "reading": "too few choices"}
    gain = (second - first)[known]
    low, high = interval(gain, data)
    reading = (
        "first is better"
        if low > 0
        else "second is better"
        if high < 0
        else "not separated"
    )
    return {
        "choices": len(data),
        "bits": round(float(gain.mean()), 4),
        "interval": [low, high],
        "reading": reading,
    }


def learning_curve(
    ids, kernels, data, families, strengths, scored, seed=0, repeats=6
) -> list[dict]:
    """Score on the same choices after training on random parts of the rest."""
    rng = np.random.default_rng(seed)
    out = []
    sizes = [s for s in (5, 10, 20, 40, 80, 160, 320, 640) if s < 0.8 * len(data)]
    for size in sizes:
        values = []
        for _ in range(repeats):
            chance = unseen_predictions(
                ids,
                kernels,
                data,
                families,
                strengths=strengths,
                keep=lambda train, n=size: [
                    train[i] for i in rng.permutation(len(train))[:n]
                ],
            )
            chance = np.where(scored, chance, np.nan)
            result = score(chance, data)
            if result["choices"]:
                values.append((result["bits_saved"], result["accuracy"] or 0.5))
        if values:
            bits, right = np.mean(values, 0)
            out.append(
                {
                    "trained_on": size,
                    "bits_saved": round(float(bits), 4),
                    "accuracy": round(float(right), 3),
                }
            )
    return out


def reliability(data: list[Choice]) -> dict:
    """How often the same question got the same answer, and the pull to a side."""
    by_id = {c.id: c for c in data}
    same = total = 0
    for c in data:
        first = by_id.get(c.repeat_of)
        if first and first.pair == c.pair:
            total += 1
            same += first.winner == c.winner
    sided = [c for c in data if c.sided and c.picked_left != 0.5]
    left = sum(c.picked_left == 1 for c in sided)
    out = {
        "repeats": total,
        "same_answer": same,
        "same_answer_interval": wilson(same, total),
        "left_picks": left,
        "sided_choices": len(sided),
        "left_share_interval": wilson(left, len(sided)),
        "ties": sum(c.picked_left == 0.5 for c in data),
    }
    if total >= 10 and same / total > 0.5:
        # If each answer flips with chance e, two agree with chance 1-2e(1-e).
        flip = (1 - math.sqrt(2 * same / total - 1)) / 2
        out["best_possible_accuracy"] = round(1 - flip, 3)
    return out
