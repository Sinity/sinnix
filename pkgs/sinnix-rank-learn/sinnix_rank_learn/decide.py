"""Which variant to use, which contrast to ask about next, and when to stop.

The worth of a variant is the sum of what its levels are worth, with a part for
levels that were declared to matter only together. One comparison is therefore
evidence about every variant with the same difference, and a combination nobody
has seen can be chosen. The model is the one of `model`, given levels instead
of items.

A question is worth what its answer is expected to add to the choice made
afterwards. An answer that cannot change the choice adds nothing, however
uncertain the model is about it. That is the difference to the arm `learn`.
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field

import numpy as np
from rank_core import Comparison, Item

from .model import Fit, fit, moderated
from .observed import Choice
from .scenario import (
    SECONDS,
    Levels,
    Scenario,
    differing,
    named,
    shown_levels,
    varied,
)

#: Arms, as recorded with an answer.
DECIDE, EXPLORE = "decide", "explore"
#: How strong preferences between two levels may be, as the variance of a
#: difference in worth, and how likely each is before any answer.
STRENGTHS = {0.3: 0.15, 1.0: 0.3, 3.0: 0.35, 10.0: 0.2}
#: The part of levels that only matter together, relative to a level's own.
TOGETHER = 0.5
#: What another level must add before it is worth leaving the default for.
CHANGE = 0.2
#: Below this a question is not worth asking, per `SECONDS` of attention.
#: `tests/test_scenario.py` holds what it leads to for simulated people.
STOP = 0.035
#: One question in this many looks somewhere else.
EXPLORE_EVERY = 7
_NODES, _WEIGHTS = np.polynomial.hermite_e.hermegauss(31)
_WEIGHTS = _WEIGHTS / _WEIGHTS.sum()


@dataclass
class Answer:
    """One line of the log as this model reads it."""

    record: Comparison
    shown: list[dict[str, str]]
    #: The dimensions it was about.
    about: list[str]
    #: Counted for the choice, or why it is not.
    unused: str | None = None

    @property
    def picked(self) -> dict[str, str] | None:
        c = self.record
        return self.shown[c.set.index(c.winner)] if c.winner in c.set else None


def read(
    scenario: Scenario, comparisons: list[Comparison], items: dict[str, Item]
) -> list[Answer]:
    out = []
    for c in comparisons:
        shown = shown_levels(c, items)
        asked = (c.provenance or {}).get("question")
        two = len(shown) == 2
        about = varied(scenario, *shown) if two else []
        answer = Answer(c, shown, about)
        known = all(
            level in scenario.dimensions[name].levels
            for row in shown
            for name, level in row.items()
            if name in scenario.dimensions
        )
        if c.kind not in ("pair", "choice-set"):
            answer.unused = c.kind
        elif asked != scenario.question:
            answer.unused = "no wording" if asked is None else "other wording"
        elif not all(shown):
            answer.unused = "no levels"
        elif not known or not all(
            set(row) <= set(scenario.dimensions) for row in shown
        ):
            answer.unused = "levels no longer offered"
        elif two and not about:
            answer.unused = "no difference in levels"
        out.append(answer)
    return out


class _Columns:
    """Levels as numbers: one column per level, one per pair declared together."""

    def __init__(self, scenario: Scenario):
        dims = scenario.dimensions
        self.own = [(d, x) for d in dims.values() for x in d.levels]
        self.own = [(d.name, x) for d, x in self.own]
        self.pairs = [
            ((a, x), (b, y))
            for a, b in scenario.together
            for x in dims[a].levels
            for y in dims[b].levels
        ]
        self.at = {key: i for i, key in enumerate([*self.own, *self.pairs])}
        # Two levels then differ with variance 1, as `model.kernel` has it.
        self.prior = np.array(
            [0.5] * len(self.own) + [0.5 * TOGETHER] * len(self.pairs)
        )

    def rows(self, combinations: list[Levels]) -> np.ndarray:
        table = np.zeros((len(combinations), len(self.at)))
        for row, levels in zip(table, combinations, strict=True):
            for item in levels.items():
                row[self.at[item]] = 1
            for a, b in self.pairs:
                if levels.get(a[0]) == a[1] and levels.get(b[0]) == b[1]:
                    row[self.at[a, b]] = 1
        return table


@dataclass
class Belief:
    """What the answers say about every combination."""

    scenario: Scenario
    answers: list[Answer]
    combinations: list[dict[str, str]]
    columns: _Columns = field(init=False)
    #: Mean and covariance of what each level is worth.
    mean: np.ndarray = field(init=False)
    covariance: np.ndarray = field(init=False)
    side: float = field(init=False)
    strength: float = field(init=False)

    def __post_init__(self):
        self.columns = _Columns(self.scenario)
        self._learn()
        self.table = self.columns.rows(self.combinations)
        default = self.scenario.fitted(self.scenario.default | self.scenario.pinned)
        self.default = default if self.scenario.default else None
        #: What a combination is worth, less what it costs to leave the default.
        self.worth = self.table @ self.mean
        if self.default:
            away = [len(varied(self.scenario, default, c)) for c in self.combinations]
            self.worth = self.worth - CHANGE * np.array(away)
        # Of equals the one closest to the default, then the first described.
        rank = [
            (-round(float(w), 9), len(differing(default, c)))
            for w, c in zip(self.worth, self.combinations, strict=True)
        ]
        self.best = min(range(len(rank)), key=rank.__getitem__) if rank else None

    @property
    def choice(self) -> dict[str, str] | None:
        return None if self.best is None else self.combinations[self.best]

    @property
    def used(self) -> list[Answer]:
        return [a for a in self.answers if not a.unused]

    def _learn(self) -> None:
        names, rows, data = [], [], []

        def name(levels: Levels) -> str:
            key = repr(sorted(levels.items()))
            if key not in names:
                names.append(key)
                rows.append(levels)
            return key

        for a in self.used:
            c, ids = a.record, [name(levels) for levels in a.shown]
            if len(ids) == 2:
                value = 0.5 if c.winner is None else float(c.winner == c.set[0])
                data.append(Choice(c.id, c.at, *ids, picked_left=value))
                continue
            won = ids[c.set.index(c.winner)]
            data += [
                Choice(
                    c.id, c.at, won, other, 1.0, weight=1 / (len(ids) - 1), sided=False
                )
                for other in ids
                if other != won
            ]
        # The levels themselves take part as items, each worth only itself, so
        # the fit also says what each of them is worth.
        size = len(self.columns.at)
        table = np.vstack([self.columns.rows(rows), np.eye(size)])
        ids = [*names, *(f"level {i}" for i in range(size))]
        kernel = {"levels": table * self.columns.prior @ table.T}
        found: tuple[float, float, Fit] | None = None
        for strength, before in STRENGTHS.items():
            model = fit(ids, kernel, data, {"levels": strength})
            likely = model.evidence + float(np.log(before))
            if found is None or likely > found[0]:
                found = likely, strength, model
        _, self.strength, model = found
        self.mean = model.mean[len(names) :]
        self.covariance = model.covariance[len(names) :, len(names) :]
        self.side = model.side

    # -- what an answer would do -------------------------------------------
    def difference(self, a: Levels, b: Levels) -> tuple[np.ndarray, float, float]:
        rows = self.columns.rows([a, b])
        c = rows[0] - rows[1]
        return c, float(c @ self.mean), max(float(c @ self.covariance @ c), 1e-12)

    def chance(self, a: Levels, b: Levels) -> float:
        """The chance that the first is preferred, wherever it stands."""
        _, mean, variance = self.difference(a, b)
        return float(moderated(mean, variance))

    def _gain(self, worth, along, mean, variance) -> float:
        """Expected growth of the best worth per answer to one comparison.

        One answer often cannot turn a choice although a few would. So it is
        computed for one, two and four alike, and the best rate counts.
        """
        p = float(moderated(mean, variance))
        noise = 1 / max(p * (1 - p), 1e-6)
        rates = []
        for n in (1, 2, 4):
            moved = np.sqrt(variance**2 / (variance + noise / n)) / variance
            after = worth[None, :] + moved * _NODES[:, None] * along[None, :]
            rates.append(float(_WEIGHTS @ after.max(1) - worth.max()) / n)
        return max(*rates, 0.0)

    def value(self, a: Levels, b: Levels) -> float:
        """What asking is expected to add: to this choice, and to later ones
        that use the same dimension, by how many of those are expected."""
        c, mean, variance = self.difference(a, b)
        along = self.covariance @ c
        value = self._gain(self.worth, self.table @ along, mean, variance)
        for name in varied(self.scenario, a, b):
            dim = self.scenario.dimensions[name]
            if dim.reuse:
                own = [self.columns.at[name, level] for level in dim.levels]
                value += dim.reuse * self._gain(
                    self.mean[own], along[own], mean, variance
                )
        return value

    def seconds(self, names: list[str]) -> float:
        """The attention a question about these dimensions takes: as stated,
        and more and more as the answers to such questions showed."""
        stated = [self.scenario.dimensions[n].seconds for n in names]
        took = [
            a.record.provenance.get("took_ms", 0) / 1000
            for a in self.answers
            if set(a.about) & set(names)
        ]
        took = [min(t, 300.0) for t in took if t > 0]
        return (2 * max(stated) + sum(took)) / (2 + len(took))

    # -- the next question ---------------------------------------------------
    def closed(self) -> set[frozenset]:
        """Pairs of levels the person called equal. Asking again would only
        test their patience."""
        return {
            frozenset((a.about[0], row[a.about[0]]) for row in a.shown)
            for a in self.used
            if a.record.kind == "pair" and a.record.winner is None and len(a.about) == 1
        }

    def asked(self) -> set[frozenset]:
        """Pairs of variants already shown together, whatever was replied."""
        return {
            frozenset(frozenset(row.items()) for row in a.shown)
            for a in self.answers
            if a.record.kind != "remark"
        }

    def contrasts(self) -> list[tuple[dict, dict]]:
        """Two variants for every two levels of every open dimension, as near
        to the present choice and to each other as the scenario allows, and in
        surroundings where they were not compared yet."""
        if self.scenario.seen is not None or self.choice is None:
            return []
        asked, closed, out = self.asked(), self.closed(), []
        partners = {
            name: {x for pair in self.scenario.together if name in pair for x in pair}
            for name in self.scenario.dimensions
        }
        grouped: dict[tuple[str, str], list[dict]] = {}
        for c in self.combinations:
            for item in c.items():
                grouped.setdefault(item, []).append(c)
        for name, dim in self.scenario.dimensions.items():
            levels = [x for x in dim.levels if (name, x) in grouped]
            for i, one in enumerate(levels):
                for other in levels[i + 1 :]:
                    if frozenset(((name, one), (name, other))) in closed:
                        continue
                    found = self._pair(
                        grouped[name, one], grouped[name, other], name, asked
                    )
                    out += found[:1]
                    # Where levels may only matter together, elsewhere is
                    # another question and not the same one again.
                    out += [
                        pair
                        for pair in found[1:]
                        if set(differing(self.choice, pair[0]))
                        & partners[name] - {name}
                    ][:2]
        if self.default and len(varied(self.scenario, self.choice, self.default)) > 1:
            # The parts may not add up, so the whole is compared once.
            whole = (dict(self.choice), dict(self.default))
            if frozenset(frozenset(x.items()) for x in whole) not in asked:
                out.append(whole)
        return out

    def _pair(self, ones, others, name, asked) -> list[tuple[dict, dict]]:
        by_rest: dict[frozenset, dict] = {}
        for c in others:
            by_rest.setdefault(frozenset((c.items()) - {(name, c[name])}), c)
        near = sorted(ones, key=lambda c: len(differing(self.choice, c)))
        found = []
        for a in near:
            b = by_rest.get(frozenset(a.items() - {(name, a[name])}))
            if b is None:
                # Something else has to change too: as little as possible.
                b = min(others, key=lambda c: len(differing(a, c)))
            if frozenset((frozenset(a.items()), frozenset(b.items()))) not in asked:
                found.append((a, b))
            if len(found) > 8:
                break
        return sorted(
            found,
            key=lambda p: len(differing(*p)) + len(differing(self.choice, p[0])) / 9,
        )

    def next(self, rng: random.Random) -> dict:
        """The question to ask, or why there is none worth asking."""
        found = [
            (self.value(a, b) / self.seconds(varied(self.scenario, a, b)), a, b)
            for a, b in self.contrasts()
        ]
        if not found:
            return {"stop": "nothing left"}
        per_second, a, b = max(found, key=lambda row: row[0])
        worth = per_second * SECONDS
        if worth < STOP:
            return {"stop": "settled", "value": round(worth, 4)}
        arm = DECIDE
        if self.used and rng.randrange(EXPLORE_EVERY) == 0:
            if elsewhere := self._elsewhere(rng):
                arm, (a, b) = EXPLORE, elsewhere
        pair = [a, b]
        rng.shuffle(pair)
        return {
            "set": pair,
            "arm": arm,
            "about": varied(self.scenario, a, b),
            "value": round(worth, 4),
        }

    def _elsewhere(self, rng: random.Random) -> tuple[dict, dict] | None:
        """One difference between variants drawn evenly from all of them. It
        tests whether what was learned near the choice also holds far off."""
        asked, closed = self.asked(), self.closed()
        for _ in range(50):
            a = rng.choice(self.combinations)
            name = rng.choice(list(a))
            near = [
                c
                for c in self.combinations
                if name in c and varied(self.scenario, a, c) == [name]
            ]
            if not near:
                continue
            b = rng.choice(near)
            pair = frozenset((frozenset(a.items()), frozenset(b.items())))
            levels = frozenset(((name, a[name]), (name, b[name])))
            if pair not in asked and levels not in closed:
                return a, b
        return None

    # -- what is told --------------------------------------------------------
    def result(self) -> dict:
        """The choice and how each dimension stands, down to the answers."""
        s, dims = self.scenario, []
        left_out = Counter(a.unused for a in self.answers if a.unused)
        for name, dim in s.dimensions.items():
            about = [a for a in self.answers if a.about == [name]]
            level = (self.choice or {}).get(name)
            levels = [
                self._level(name, x, says, level, about)
                for x, says in dim.levels.items()
            ]
            standing = self._standing(name, level, about, levels)
            dims.append(
                {
                    "name": name,
                    "what": dim.what,
                    "chosen": level,
                    "default": s.default.get(name),
                    "standing": standing,
                    "told": _told(standing, level, levels),
                    "levels": levels,
                    "answers": [a.record.id for a in about],
                }
            )
        return {
            "question": s.question,
            "context": s.context,
            "choice": self.choice,
            "label": s.label(self.choice) if self.choice and s.default else None,
            "id_part": named(self.choice) if self.choice else None,
            "is_default": bool(self.default) and self.choice == self.default,
            "default": self.default,
            "because": s.because,
            "use": s._filled(s.use, self.choice) if s.use and self.choice else None,
            "seen_whole": any(self.choice in a.shown for a in self.answers),
            "answers_used": len(self.used),
            "answers_not_used": dict(sorted(left_out.items())),
            "dimensions": dims,
        }

    def _level(self, name, level, says, chosen, about) -> dict:
        used = [a for a in about if not a.unused]
        shown = [a for a in used if any(r[name] == level for r in a.shown)]
        row = {
            "name": level,
            "says": says,
            "shown": len(shown),
            "picked": sum(
                a.picked is not None and a.picked[name] == level for a in shown
            ),
            "tied": sum(a.picked is None for a in shown),
            "offered": any(c.get(name) == level for c in self.combinations),
        }
        if used and chosen and level != chosen:
            c = np.zeros(len(self.columns.at))
            c[self.columns.at[name, chosen]] = 1
            c[self.columns.at[name, level]] = -1
            spread = max(float(c @ self.covariance @ c), 1e-12)
            row["chosen_preferred"] = round(
                float(moderated(float(c @ self.mean), spread)), 2
            )
        return row

    def _standing(self, name, level, about, levels) -> str:
        """In one word, where a dimension stands."""
        if name in self.scenario.pinned:
            return "kept"
        if level is None:
            return "does not apply"
        used = [a for a in about if not a.unused]
        if not used:
            return "not asked"
        if all(a.picked is None for a in used):
            return "no difference"
        against = [r["chosen_preferred"] for r in levels if "chosen_preferred" in r]
        return "preferred" if min(against, default=0) >= 0.7 else "unclear"


def _told(standing: str, level: str | None, levels: list[dict]) -> str:
    """The standing with the counts and the estimate behind it."""
    row = next((r for r in levels if r["name"] == level), None)
    plain = {
        "kept": f"{level} is kept, so it is not asked about",
        "does not apply": "does not apply to the present choice",
        "not asked": f"not asked; {level} is the default",
        "no difference": "you saw no difference between "
        + " and ".join(r["name"] for r in levels if r["tied"]),
    }
    if standing in plain:
        return plain[standing]
    many = "" if row["shown"] == 1 else "s"
    counts = f"{level} was picked in {row['picked']} of {row['shown']} direct comparison{many}"
    rivals = [r for r in levels if "chosen_preferred" in r]
    near = min(rivals, key=lambda r: r["chosen_preferred"])
    chance = f"{near['chosen_preferred']:.0%} likely to be preferred to {near['name']}"
    return f"{counts}; {chance}"
