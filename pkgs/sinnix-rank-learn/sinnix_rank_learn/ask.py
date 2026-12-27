"""Which question to put next, and why.

Each question belongs to one arm, recorded with the answer:

- `cover`: several items not shown before, the best of them to be picked. Only
  in domains that ask for it, and first.
- `random`: two items drawn evenly. The only unbiased test of a model.
- `learn`: the pair whose answer should say most about what is liked.
- `discover`: an unjudged item that may be liked, against a known favourite.
- `repeat`: an earlier question again, sides swapped, to measure consistency.
- `probe`: two items alike to the model except in one respect that a stated
  hypothesis is about.
"""

from __future__ import annotations

import random
from collections import Counter

import numpy as np
from rank_core import Item

from .evaluate import MIN_FAMILIES, block_of
from .model import Fit, expected_information
from .observed import Choice

SHARES = {"random": 0.25, "learn": 0.4, "discover": 0.2, "repeat": 0.1, "probe": 0.05}
#: Questions between an answer and its repeat, so it is not recalled.
REPEAT_GAP = 12


class Asker:
    def __init__(
        self,
        items: dict[str, Item],
        families: dict[str, str],
        rng: random.Random,
        usable: set[str] | None = None,
        cover: int = 0,
        across: bool = False,
    ):
        self.items, self.ids, self.rng = items, list(items), rng
        self.cover, self.across = cover, across
        #: Items that can still be shown, and those of them to ask about.
        self.showable = [i for i in items if usable is None or i in usable]
        self.usable = self.showable
        self.families = families
        blocked = len(set(families.values())) >= MIN_FAMILIES
        self.block = {i: block_of(families[i]) if blocked else 0 for i in self.ids}
        self.fit: Fit | None = None
        self.data: list[Choice] = []
        self.asked: set[frozenset[str]] = set()
        self.recent: list[str] = []
        #: Open hypotheses: id, how strongly each item has the property, sign,
        #: worth without that property, and probes still wanted.
        self.probes: list[dict] = []

    def update(
        self,
        fit: Fit,
        data: list[Choice],
        asked: set[frozenset[str]],
        not_known: set[str] = frozenset(),
    ) -> None:
        self.fit, self.data, self.asked = fit, data, asked
        self.set_aside(not_known)

    def set_aside(self, not_known: set[str]) -> None:
        self.usable = [i for i in self.showable if i not in not_known]

    def shares(self) -> dict[str, float]:
        shares = dict(SHARES)
        if len(self.data) < 10:
            shares["discover"] = 0.0
        if len(self.data) <= REPEAT_GAP:
            shares["repeat"] = 0.0
        shares["probe"] = 0.25 if self.probes else 0.0
        return shares

    def next(self, arm: str | None = None) -> dict:
        """The next question: `set` in display order, `arm` and its details."""
        if arm is None and (question := self._cover()):
            self.recent = (self.recent + question["set"])[-max(8, self.cover) :]
            return {"arm": "cover"} | question
        shares = self.shares()
        order = [arm] if arm else []
        while shares:
            pick = self.rng.choices(list(shares), [w + 1e-9 for w in shares.values()])[
                0
            ]
            del shares[pick]
            if pick not in order:
                order.append(pick)
        for name in [*order, "random"]:
            question = getattr(self, f"_{name}")()
            if question:
                self.recent = (self.recent + question["set"])[-8:]
                return {"arm": name} | question
        # Every pair has been asked: asking again measures consistency.
        return {"arm": "random", "set": self.rng.sample(self.usable, 2)}

    def _show(self, pair, **details) -> dict:
        pair = [str(i) for i in pair]
        self.rng.shuffle(pair)
        return {"set": pair} | details

    def _cover(self):
        shown = set().union(*self.asked) if self.asked else set()
        new = [i for i in self.usable if i not in shown and i not in self.recent]
        if self.cover < 2 or not new:
            return None
        chosen = self.rng.sample(new, min(self.cover, len(new)))
        fill = [i for i in self.usable if i in shown and i not in self.recent]
        chosen += self.rng.sample(fill, min(self.cover - len(chosen), len(fill)))
        return self._show(chosen) if len(chosen) > 1 else None

    def _pairs(self, count: int) -> list[tuple[str, str]]:
        """Distinct unasked pairs, evenly drawn; from within a block unless
        the domain wants one order across all of them."""
        by_block: dict[int, list[str]] = {}
        for item_id in self.usable:
            block = 0 if self.across else self.block[item_id]
            by_block.setdefault(block, []).append(item_id)
        groups = [g for g in by_block.values() if len(g) > 1]
        if not groups:
            return []
        sizes = [len(g) * (len(g) - 1) for g in groups]
        found = {}
        for _ in range(count * 3):
            pair = tuple(self.rng.sample(self.rng.choices(groups, sizes)[0], 2))
            key = frozenset(pair)
            if key in self.asked or key in found:
                continue
            if self.families[pair[0]] == self.families[pair[1]] and len(self.ids) > 50:
                continue
            found[key] = pair
            if len(found) >= count:
                break
        fresh = [p for p in found.values() if not set(p) & set(self.recent)]
        return fresh or list(found.values())

    def _random(self):
        pairs = self._pairs(4)
        return self._show(pairs[0]) if pairs else None

    def _learn(self):
        pairs = self._pairs(3000)
        if not pairs or self.fit is None:
            return None
        mean, variance = self.fit.difference(
            [a for a, _ in pairs], [b for _, b in pairs]
        )
        gain = expected_information(mean, variance)
        best = np.argsort(-gain)[: max(1, min(10, len(pairs) // 4))]
        k = int(self.rng.choice(list(best)))
        return self._show(pairs[k], expected_bits=round(float(gain[k]), 4))

    def _discover(self):
        if self.fit is None:
            return None
        shown = Counter(i for c in self.data for i in (c.left, c.right))
        known = [i for i in self.usable if shown[i]]
        new = [i for i in self.usable if not shown[i] and i not in self.recent]
        if not known or not new:
            return None
        worth = self.fit.mean
        spread = np.sqrt(np.maximum(np.diag(self.fit.covariance), 0))
        index = self.fit.index
        # One plausible worth each: likely good or simply uncertain can win.
        draw = {i: self.rng.gauss(worth[index[i]], spread[index[i]]) for i in new}
        candidate = max(draw, key=draw.get)
        leaders = sorted(known, key=lambda i: -worth[index[i]])[:8]
        leaders = [i for i in leaders if frozenset((i, candidate)) not in self.asked]
        return self._show([candidate, self.rng.choice(leaders)]) if leaders else None

    def _repeat(self):
        repeated = {c.repeat_of for c in self.data}
        old = [
            c
            for c in self.data[:-REPEAT_GAP]
            if c.sided
            and c.id not in repeated
            and not c.repeat_of
            and not {c.left, c.right} & set(self.recent)
            and {c.left, c.right} <= set(self.usable)
        ]
        if not old:
            return None
        first = self.rng.choice(old)
        return {"set": [first.right, first.left], "repeat_of": first.id}

    def _probe(self):
        wanted = [p for p in self.probes if p["remaining"] > 0]
        if not wanted:
            return None
        probe = self.rng.choice(wanted)
        level, rest = probe["level"], probe["rest"]
        index = {i: k for k, i in enumerate(self.ids)}
        pairs = [
            p
            for p in self._pairs(3000)
            if abs(level[index[p[0]]] - level[index[p[1]]]) >= 1.5
        ]
        pairs.sort(key=lambda p: abs(rest[index[p[0]]] - rest[index[p[1]]]))
        if not pairs:
            return None
        return self._show(self.rng.choice(pairs[:15]), hypothesis=probe["id"])
