"""Ways to turn preferences into an order of the playlist.

- strict: by estimated worth, best first. Neighbours are often a coin toss.
- tiers: only clear differences count. Inside a tier the present order stays,
  so what is not known changes nothing and costs no move.
- variety: the tiers, with videos by one maker spread out inside each.
- novelty: the tiers, with what was on least and longest ago first inside each.

The last two are wishes about the sequence. They only arrange videos that
preference does not tell apart, and never move one to another tier.

Entries that cannot be played, and later copies of a video, go to the end in
their present order. Nothing is ever dropped.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field

import numpy as np
from sinnix_rank_learn import evaluate
from sinnix_rank_learn.model import Fit, fit
from sinnix_rank_learn.study import MIN_CHOICES, Study

from . import tracks
from .moves import around, moves
from .reorder import forecast
from .youtube import DAILY

KINDS = ("strict", "tiers", "variety", "novelty")
#: An item leaves a tier when the tier's best is this surely better.
CLEAR = 0.8
#: Entries between two videos by the same maker, where the tier allows it.
APART = 3


def surely(model: Fit, a: str, b: str) -> float:
    """The probability that `a` is worth more than `b`."""
    i, j = model.index[a], model.index[b]
    cov = model.covariance
    spread = math.sqrt(max(cov[i, i] + cov[j, j] - 2 * cov[i, j], 1e-12))
    return 0.5 * (1 + math.erf((model.mean[i] - model.mean[j]) / spread / math.sqrt(2)))


@dataclass
class Order:
    kind: str
    #: Entry names, first to last.
    entries: list[str]
    #: Videos of each tier, best tier first; one tier each for `strict`.
    tiers: list[list[str]] = field(default_factory=list)
    tail: int = 0
    #: Entries without a video, which YouTube cannot move. They keep their place.
    fixed: frozenset[str] = frozenset()


def _tiers(ranked: list[str], place: dict[str, int], model: Fit) -> list[list[str]]:
    out: list[list[str]] = []
    for video in ranked:
        if out and surely(model, out[-1][0], video) < CLEAR:
            out[-1].append(video)
        else:
            out.append([video])
    return [sorted(tier, key=place.get) for tier in out]


def _spread(tiers: list[list[str]], maker: dict[str, str]) -> list[list[str]]:
    """Reorder inside each tier so that a maker's videos stand apart."""
    recent: list[str] = []
    out = []
    for tier in tiers:
        left, row = list(tier), []
        while left:
            count = Counter(maker[v] for v in left)
            near = recent[-APART:]
            free = [v for v in left if maker[v] not in near]
            # A maker with many videos left must start early enough to fit.
            pressed = [
                v for v in free if (count[maker[v]] - 1) * (APART + 1) + 1 >= len(left)
            ]
            last = {m: k for k, m in enumerate(recent)}
            pick = (pressed or free or [min(left, key=lambda v: last[maker[v]])])[0]
            left.remove(pick)
            row.append(pick)
            recent.append(maker[pick])
        out.append(row)
    return out


def _fresh(tiers: list[list[str]], seen: dict[str, dict]) -> list[list[str]]:
    """Without any record of playing first, then by the last time it was on.
    No record can also mean that no log was kept; it still says "not lately"."""

    def last(video):
        row = seen.get(video) or {}
        return (row.get("last") or "", row.get("seconds") or 0)

    return [sorted(tier, key=last) for tier in tiers]


def arrange(
    rows: list[dict],
    model: Fit,
    kind: str,
    videos: dict[str, dict],
    seen: dict[str, dict] | None = None,
) -> Order:
    """The entries of a reading in the order `kind` gives them."""
    first: dict[str, str] = {}
    tail = []
    fixed = frozenset(row["name"] for row in rows if row["state"] != "ok")
    for row in rows:
        if row["name"] in fixed:
            continue
        if row["video"] in first or row["video"] not in model.index:
            tail.append(row["name"])
        else:
            first[row["video"]] = row["name"]
    place = {video: k for k, video in enumerate(first)}
    ranked = sorted(first, key=lambda v: (-model.mean[model.index[v]], place[v]))
    if kind == "strict":
        tiers = [[v] for v in ranked]
    else:
        tiers = _tiers(ranked, place, model)
        if kind == "variety":
            maker = {
                v: tracks.channel(videos.get(v, {}).get("channel")) or v for v in first
            }
            tiers = _spread(tiers, maker)
        elif kind == "novelty":
            tiers = _fresh(tiers, seen or {})
    entries = [first[v] for tier in tiers for v in tier] + tail
    entries = around(entries, [row["name"] for row in rows], fixed)
    return Order(kind, entries, tiers, len(tail), fixed)


def cost(rows: list[dict], order: Order) -> dict:
    """What bringing the playlist into this order takes."""
    count = len(moves([r["name"] for r in rows], order.entries, order.fixed))
    units = forecast(count, len(rows))
    return {
        "moves": count,
        "units": units,
        "days": -(-units // DAILY) if count else 0,
    }


def quality(order: Order, model: Fit, videos: dict[str, dict]) -> dict:
    """What the model itself expects of an order. Not a test of the model."""
    ranked = [v for tier in order.tiers for v in tier]
    at = [model.index[v] for v in ranked]
    mean, cov = model.mean[at], model.covariance[np.ix_(at, at)]
    spread = np.sqrt(
        np.maximum(cov.diagonal()[:, None] + cov.diagonal() - 2 * cov, 1e-12)
    )
    gap = (mean[:, None] - mean) / spread / math.sqrt(2)
    above = np.triu_indices(len(at), 1)
    right = [0.5 * (1 + math.erf(x)) for x in gap[above]]
    makers = [tracks.channel(videos.get(v, {}).get("channel")) for v in ranked]
    return {
        "tiers": len(order.tiers),
        "expected_right": round(float(np.mean(right)), 3) if right else None,
        "same_maker_in_a_row": sum(
            bool(a) and a == b for a, b in zip(makers, makers[1:], strict=False)
        ),
    }


def tested(study: Study) -> dict | None:
    """How strict order and tiers do on answers they were not made from.

    Only questions drawn at random count. An answer about two videos of one
    tier is neither right nor wrong: the tiers do not claim to know.
    """
    asked = [
        k
        for k, c in enumerate(study.data)
        if c.arm == "random" and c.picked_left in (0.0, 1.0)
    ]
    if len(asked) < MIN_CHOICES:
        return None
    whole = study.fit()
    parts = study.parts(whole.strengths)
    fold = [evaluate.block_of(" ".join(sorted(c.pair))) for c in study.data]
    out = {"answers": len(asked), "strict_right": 0, "tiers_right": 0, "tiers_wrong": 0}
    place = {v: k for k, v in enumerate(study.ids)}
    for block in sorted({fold[k] for k in asked}):
        test = [k for k in asked if fold[k] == block]
        held = {study.data[k].pair for k in test}
        train = [c for c in study.data if c.pair not in held]
        model = fit(study.ids, parts, train, whole.strengths)
        ranked = sorted(
            study.ids, key=lambda v: (-model.mean[model.index[v]], place[v])
        )
        tier = {v: n for n, row in enumerate(_tiers(ranked, place, model)) for v in row}
        rank = {v: k for k, v in enumerate(ranked)}
        for k in test:
            c = study.data[k]
            won, lost = (c.left, c.right) if c.picked_left else (c.right, c.left)
            out["strict_right"] += rank[won] < rank[lost]
            out["tiers_right"] += tier[won] < tier[lost]
            out["tiers_wrong"] += tier[won] > tier[lost]
    return out
