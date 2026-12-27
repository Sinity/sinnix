"""Does a taste carry from one domain to another?

All domains must have vectors from the same model, so a direction in that
space means the same in each. The worth of an item is a direction's reading of
its vector, plus the controls of its domain, plus the item alone. The
directions of two domains correlate by `alike`: 1 is one taste, 0 are
unrelated ones, below 0 opposite ones. How alike they are is learned with
everything else, so an unhelpful source should fade out by itself.

Whether the source helped is judged on random questions of the target about
items held out in every domain. It has to beat the target's own answers and
the same source with its vectors dealt out at random or its answers flipped.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from pathlib import Path
from statistics import NormalDist

import numpy as np
from sinnix_lib.ledger import utc_ts

from . import contrasts, evaluate, represent
from .evaluate import MIN_FAMILIES, MIN_SCORED, block_of
from .model import SIDE_VARIANCE, _Answers, fit, kernel, moderated, slopes
from .observed import Choice, digest, grouped
from .study import ALONE, MIN_CHOICES, MIN_WITH_INPUT, SEED, Study

#: Shuffled sources the real one is held against.
SHUFFLES = 8
#: Log evidence by which a value must trail the best to be passed over.
RULED_OUT = 10.0


@dataclass
class Side:
    """One domain as seen through one input, reduced to items that have it."""

    name: str
    study: Study
    part: str
    ids: list[str]
    rows: np.ndarray
    controls: dict[str, np.ndarray]
    data: list[Choice]
    left_out: int

    @property
    def label(self) -> str:
        return f"{self.name}:{self.part}" if self.part else self.name

    @property
    def answers(self) -> int:
        return len({c.id for c in self.data})


class NotComparable(ValueError):
    """The domains cannot be held against each other at all."""


def shared_model(studies: list[Study], wanted: str | None = None) -> str:
    """The vector model all domains have, the most widely used one first."""
    runs = [represent.load_vectors(s.derived / "vectors") for s in studies]
    names = set.intersection(*(set(r) for r in runs))
    if wanted:
        names = {n for n in names if n.startswith(wanted)}
    if not names:
        have = "; ".join(
            f"{s.domain}: {', '.join(sorted(r)) or 'none'}"
            for s, r in zip(studies, runs, strict=True)
        )
        raise NotComparable(f"no vector model that every domain has ({have})")
    return max(names, key=lambda n: (sum(len(r[n].rows) for r in runs), n))


def side(study: Study, part: str, model: str) -> Side:
    vectors = represent.load_vectors(study.derived / "vectors")[model]
    found = represent.item_matrix(study.items, vectors, part)
    if found is None:
        parts = {p for i in study.items.values() for p in represent.fragments(i)}
        named = ", ".join(sorted(p or "(the item itself)" for p in parts))
        raise NotComparable(
            f"{study.domain}: no vectors of {model} for {part or 'the item itself'}. "
            f"Its inputs: {named}"
        )
    rows, known = found
    keep = np.flatnonzero(known)
    ids = [study.ids[k] for k in keep]
    inside = set(ids)
    data = [c for c in study.data if c.left in inside and c.right in inside]
    return Side(
        study.domain,
        study,
        part,
        ids,
        rows[keep].astype(float),
        {k: table[np.ix_(keep, keep)] for k, table in study.controls.items()},
        data,
        len(study.data) - len(data),
    )


def blocks_of(sides: list[Side]) -> tuple[list[np.ndarray], list[int]]:
    """The block of every item, and how many groups each domain's items form.

    Items belong together, in whichever domains they are, if they are the same
    thing or share a family or anything else either domain holds out.
    """
    held = dict.fromkeys(k for s in sides for k in s.study.settings.hold_out)
    keys = []
    for n, s in enumerate(sides):
        for i in s.ids:
            item = s.study.items[i]
            row = [("content", represent.content_id(item))]
            row += [(k, str(item.meta[k])) for k in held if item.meta.get(k)]
            keys.append([*row, ("near", n, s.study.families[i])])
    group = grouped(keys)
    # The last domain is the one tested. Its questions were asked within blocks
    # of its families, so a group goes to the block of a family it contains.
    names: dict[int, str] = {}
    every = [s.study.families[i] for s in sides for i in s.ids]
    for g, name in reversed(list(zip(group, every, strict=True))):
        names.setdefault(g, name)
    blocks, counts, at = [], [], 0
    for s in sides:
        mine = group[at : at + len(s.ids)]
        at += len(s.ids)
        blocks.append(np.array([block_of(names[g]) for g in mine]))
        counts.append(len(set(mine)))
    return blocks, counts


class Joint:
    """The worths of several domains under one prior, in terms of the choices."""

    def __init__(self, sides: list[Side], blocks: list[np.ndarray]):
        self.sides = sides
        self.start = np.cumsum([0, *(len(s.ids) for s in sides)])
        self.ids = [f"{n}:{i}" for n, s in enumerate(sides) for i in s.ids]
        self.data = [
            replace(c, left=f"{n}:{c.left}", right=f"{n}:{c.right}")
            for n, s in enumerate(sides)
            for c in s.data
        ]
        self.of = np.array([n for n, s in enumerate(sides) for _ in s.data])
        block = dict(zip(self.ids, np.concatenate(blocks), strict=True))
        self.held = np.array([[block[c.left], block[c.right]] for c in self.data])
        # Sounds and pictures sit apart even in a shared space, and spread
        # differently. Every domain is centred and scaled by itself.
        scaled = []
        for s in sides:
            rows = s.rows - s.rows.mean(0)
            spread = 2 * (rows**2).sum() / max(len(rows) - 1, 1)
            scaled.append(rows / np.sqrt(max(spread, 1e-12)))
        self.rows = scaled
        self.answers = _Answers(self.data, {i: k for k, i in enumerate(self.ids)})
        self.vectors = self._between(np.vstack(scaled))
        self.beside = [self._beside(n) for n in range(len(sides))]

    def _between(self, rows: np.ndarray) -> np.ndarray:
        gap = rows[self.answers.left] - rows[self.answers.right]
        return gap @ gap.T

    def _beside(self, n: int) -> dict[str, np.ndarray]:
        """What only concerns one domain, between its own choices."""
        s = self.sides[n]
        mine = np.flatnonzero(self.of == n)
        out = {}
        index = {i: k for k, i in enumerate(s.ids)}
        own = _Answers(s.data, index) if s.data else None
        for name, table in (s.controls | {ALONE: 0.5 * np.eye(len(s.ids))}).items():
            out[name] = np.zeros((len(self.data), len(self.data)))
            if own:
                out[name][np.ix_(mine, mine)] = own.between(table)
        return out

    def dealt(self, sources: list[int], rng) -> np.ndarray:
        """The vector part with every source item given another one's vector."""
        rows = [
            r[rng.permutation(len(r))] if n in sources else r
            for n, r in enumerate(self.rows)
        ]
        return self._between(np.vstack(rows))

    def strengths(self, n: int, train: np.ndarray) -> dict[str, float]:
        """How much each part counts in one domain, from its own answers."""
        s = self.sides[n]
        at = np.flatnonzero(self.of == n)
        data = [s.data[k - at[0]] for k in np.flatnonzero(train & (self.of == n))]
        parts = {"vectors": kernel(s.rows)} | s.controls
        parts |= {ALONE: 0.5 * np.eye(len(s.ids))}
        return fit(s.ids, parts, data).strengths if data else dict.fromkeys(parts, 1.0)

    def predict(self, use, test, strengths, alikes, vectors=None, target=None):
        """Chances for `test` from the answers in `use`, averaged over how
        alike the tastes may be, and the weight of each possibility."""
        vectors = self.vectors if vectors is None else vectors
        scale = np.sqrt([s["vectors"] for s in strengths])[self.of]
        joint = vectors * np.outer(scale, scale)
        same = self.of[:, None] == self.of[None, :]
        beside = sum(
            strengths[n][name] * table
            for n, parts in enumerate(self.beside)
            for name, table in parts.items()
        )
        rows, asked = np.flatnonzero(use), np.flatnonzero(test)
        part = _Part(self.answers, rows, target)
        chances, evidence = {}, {}

        def consider(k, start=None):
            alike = alikes[k]
            table = np.where(same, joint, alike * joint) + beside
            start, a, root, lower, value = part.solve(table[np.ix_(rows, rows)], start)
            cross = table[np.ix_(rows, asked)]
            half = np.linalg.solve(lower, root[:, None] * cross)
            variance = np.maximum(table[asked, asked] - (half**2).sum(0), 0)
            pull = SIDE_VARIANCE * float(part.sided @ a) * self.answers.sided[asked]
            chances[k] = moderated(cross.T @ a + pull, variance)
            evidence[k] = value
            return start

        # Outwards from the value nearest 0, until one is ruled out.
        middle = int(np.argmin(np.abs(alikes)))
        first = consider(middle)
        for way in (1, -1):
            k, start = middle + way, first
            while 0 <= k < len(alikes):
                start = consider(k, start)
                if evidence[k] < max(evidence.values()) - RULED_OUT:
                    break
                k += way
        weight = np.zeros(len(alikes))
        for k, value in evidence.items():
            weight[k] = np.exp(value - max(evidence.values()))
        weight /= weight.sum()
        return sum(weight[k] * chance for k, chance in chances.items()), weight


class _Part(_Answers):
    """Some of the answers, with the sources' picks replaced if asked."""

    def __init__(self, whole: _Answers, rows: np.ndarray, target=None):
        self.left, self.right = whole.left[rows], whole.right[rows]
        self.target = (whole.target if target is None else target)[rows]
        self.weight, self.sided = whole.weight[rows], whole.sided[rows]
        self.pull = SIDE_VARIANCE * np.outer(self.sided, self.sided)


def possible(domains: int) -> np.ndarray:
    """How alike the tastes may be, 0 included. More than two domains cannot
    all be opposites of each other."""
    below = -(-4 // (domains - 1))
    return np.arange(-below, below * (domains - 1) + 1) / (below * (domains - 1))


def _random_arm(data: list[Choice]) -> np.ndarray:
    fair = {c.id for c in data if c.arm == "random"}
    return np.array([c.id in fair or c.repeat_of in fair for c in data], bool)


def _missing(sides: list[Side], target: int, groups: int, scored: int) -> list[str]:
    """What is not there yet, as sentences; empty if a result can be given."""
    out = []
    for n, s in enumerate(sides):
        if len(s.ids) < MIN_WITH_INPUT:
            out.append(
                f"{s.label}: {len(s.ids)} of {MIN_WITH_INPUT} items with a vector"
            )
        if s.answers < MIN_CHOICES:
            out.append(f"{s.label}: {s.answers} of {MIN_CHOICES} answers")
        if n == target and groups < MIN_FAMILIES:
            out.append(f"{s.label}: {groups} of {MIN_FAMILIES} separate groups")
        if n == target and scored < MIN_SCORED:
            out.append(
                f"{s.label}: {scored} of {MIN_SCORED} answers to random questions"
            )
    return out


def carries(sides: list[Side], seed: int = SEED, curve: bool = True) -> dict:
    """How far the other domains' answers help to predict the last one's."""
    target, sources = len(sides) - 1, list(range(len(sides) - 1))
    blocks, counts = blocks_of(sides)
    held = list(dict.fromkeys(k for s in sides for k in s.study.settings.hold_out))
    data = sides[target].data
    fair = _random_arm(data)
    out = {
        "kind": "computed",
        "from": [s.label for s in sides[:-1]],
        "to": sides[-1].label,
        "held_out": held,
        "have": {
            s.label: {"answers": s.answers, "items": len(s.ids), "groups": counts[n]}
            | ({"choices_without_this_input": s.left_out} if s.left_out else {})
            for n, s in enumerate(sides)
        },
    }
    scored = len({c.id for c, k in zip(data, fair, strict=True) if k})
    if missing := _missing(sides, target, counts[target], scored):
        return out | {"status": "too little to say", "missing": missing}
    joint, rng = Joint(sides, blocks), np.random.default_rng(seed)
    mine = joint.of == target
    asked = np.flatnonzero(mine)
    alikes = possible(len(sides))
    every = np.ones(len(mine), bool)
    dealt = [joint.dealt(sources, rng) for _ in range(SHUFFLES)]
    flips = [_flipped(joint, mine, rng) for _ in range(SHUFFLES)]
    names = ["alone", "source_only", "one_taste", "together"]
    chances = {n: np.full(len(mine), np.nan) for n in names}
    luck = {n: np.full((SHUFFLES, len(mine)), np.nan) for n in ("dealt", "flipped")}
    folds = []
    pairs = [frozenset(row) for row in joint.held.tolist()]
    for block in sorted({pairs[k] for k in asked}, key=sorted):
        test = mine & np.array([pair == block for pair in pairs])
        train = np.array([not pair & block for pair in pairs])
        if not (train & mine).any() or not (train & ~mine).any():
            continue
        strengths = [joint.strengths(n, train) for n in range(len(sides))]
        folds.append((test, train, strengths))

        def put(where, use, alikes=alikes, test=test, strengths=strengths, **other):
            where[test] = joint.predict(use, test, strengths, alikes, **other)[0]

        put(chances["alone"], train & mine, [0.0])
        # Without the target's answers its own strengths are not known either.
        lent = [*strengths[:-1], _lent(strengths[:-1], strengths[-1])]
        put(chances["source_only"], train & ~mine, [1.0], strengths=lent)
        put(chances["one_taste"], train, [1.0])
        put(chances["together"], train)
        for k in range(SHUFFLES):
            put(luck["dealt"][k], train, vectors=dealt[k])
            put(luck["flipped"][k], train, target=flips[k])
    chances = {n: np.where(fair, c[mine], np.nan) for n, c in chances.items()}
    lost = {n: evaluate.losses(c, data) for n, c in chances.items()}
    for name, rows in luck.items():
        fits = [evaluate.losses(np.where(fair, r[mine], np.nan), data) for r in rows]
        lost[name] = np.mean(fits, 0)
    against = {
        "alone": evaluate.advantage(lost["together"], lost["alone"], data),
        "vectors_dealt_at_random": evaluate.advantage(
            lost["together"], lost["dealt"], data
        ),
        "answers_flipped_at_random": evaluate.advantage(
            lost["together"], lost["flipped"], data
        ),
    }
    strengths = [joint.strengths(n, every) for n in range(len(sides))]
    _, weight = joint.predict(every, mine, strengths, alikes)
    out |= {
        "status": "evaluated",
        "models": {n: evaluate.score(c, data) for n, c in chances.items()},
        "together_against": against,
        "one_taste_against_alone": evaluate.advantage(
            lost["one_taste"], lost["alone"], data
        ),
        "alike": _alike(alikes, weight),
    }
    out["reading"] = reading(out)
    if curve:
        out["learning_curve"] = _curve(joint, folds, mine, fair, data, alikes, rng)
    return out


def _lent(sources: list[dict], target: dict) -> dict[str, float]:
    return {
        name: float(np.mean([s[name] for s in sources if name in s] or [0.3]))
        for name in target
    }


def _flipped(joint: Joint, mine: np.ndarray, rng) -> np.ndarray:
    """All picks, with a coin thrown for every answer the sources gave."""
    turn = {}
    out = joint.answers.target.copy()
    for k in np.flatnonzero(~mine):
        if turn.setdefault(joint.data[k].id, rng.random() < 0.5):
            out[k] = 1 - out[k]
    return out


def _alike(values: np.ndarray, weight: np.ndarray) -> dict:
    order = np.cumsum(weight)
    low, high = (float(values[np.searchsorted(order, q)]) for q in (0.025, 0.974))
    return {
        "estimate": round(float(values @ weight), 2),
        "interval": [round(low, 2), round(high, 2)],
        "chance_opposite": round(float(weight[values < -1e-9].sum()), 3),
    }


def reading(row: dict) -> str:
    against = row["together_against"]
    if against["alone"]["reading"] == "second is better":
        return "hurts"
    if all(r["reading"] == "first is better" for r in against.values()):
        return "helps"
    if row["one_taste_against_alone"]["reading"] == "second is better":
        return "different taste"
    if against["alone"]["reading"] == "first is better":
        return "no better than a shuffled source"
    return "not separated"


def _curve(joint, folds, mine, fair, data, alikes, rng, repeats=3) -> list[dict]:
    """With and without the source, by how many answers the target has."""
    most = int(mine.sum())
    out = []
    for size in (s for s in (5, 10, 20, 40, 80, 160, 320) if s < 0.8 * most):
        saved = {"alone": [], "together": []}
        for _ in range(repeats):
            found = {n: np.full(len(mine), np.nan) for n in saved}
            for test, train, strengths in folds:
                some = rng.permutation(np.flatnonzero(train & mine))[:size]
                use = np.zeros(len(mine), bool)
                use[some] = True
                for name, rows, choices in (
                    ("alone", use, [0.0]),
                    ("together", use | (train & ~mine), alikes),
                ):
                    found[name][test] = joint.predict(rows, test, strengths, choices)[0]
            for name, chance in found.items():
                row = evaluate.score(np.where(fair, chance[mine], np.nan), data)
                saved[name].append(row["bits_saved"])
        out.append(
            {"trained_on": size}
            | {n: round(float(np.mean(v)), 4) for n, v in saved.items()}
        )
    return out


def shared_properties(sides: list[Side], model: str) -> dict:
    """Which contrasts point the same way in several domains.

    The slope of worth along each contrast, beside every domain's controls and
    items. The intervals allow for the number of contrasts tried.
    """
    found: dict[tuple, dict] = {}
    for s in sides:
        if s.answers < MIN_CHOICES:
            continue
        vectors = represent.load_vectors(s.study.derived / "vectors")[model]
        names, table = s.study.features
        keep = [s.study.index[i] for i in s.ids]
        measured = {n: table[keep, k] for k, n in enumerate(names)}
        asked = contrasts.asked_of(s.study.contrasts, s.part)
        # Only the same phrases ask the same thing.
        wording = {c.name: c.pairs for c in asked}
        names, columns, _ = contrasts.read(
            asked,
            s.rows,
            np.ones(len(s.ids), bool),
            vectors,
            measured,
            SEED,
        )
        beside = s.controls | {ALONE: 0.5 * np.eye(len(s.ids))}
        strengths = fit(s.ids, beside, s.data).strengths
        steps = slopes(s.ids, beside, strengths, s.data, columns)
        reach = NormalDist().inv_cdf(1 - 0.025 / max(len(names), 1))
        for name, (step, spread) in zip(names, steps, strict=True):
            found.setdefault((name, wording[name]), {})[s.label] = {
                "worth_per_step": round(step, 3),
                "interval": [
                    round(step - reach * spread, 3),
                    round(step + reach * spread, 3),
                ],
            }
    out = {}
    for (name, _), rows in found.items():
        if len(rows) > 1:
            signs = [_sign(r["interval"]) for r in rows.values()]
            told = [s for s in signs if s]
            out[name] = {"domains": rows} | {
                "reading": "opposite"
                if len(set(told)) > 1
                else "shared"
                if len(told) > 1
                else "in one only"
                if told
                else "unclear"
            }
    return out


def _sign(interval) -> int:
    return 1 if interval[0] > 0 else -1 if interval[1] < 0 else 0


def report(
    named: list[tuple[str, Path, str]], model: str | None = None, seed: int = SEED
) -> dict:
    """Every domain to every other, and all others together to each."""
    studies: dict[str, Study] = {}
    for name, path, _ in named:
        studies.setdefault(name, Study(name, path))
    used = shared_model(list(studies.values()), model)
    sides = [side(studies[name], part, used) for name, _, part in named]
    ways = [[a, b] for a in sides for b in sides if a is not b]
    if len(sides) > 2:
        ways += [[*(a for a in sides if a is not b), b] for b in sides]
    recipe = {
        "transfer": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16],
        "seed": seed,
        "vectors": used,
        "domains": {n: s.recipe() for n, s in studies.items()},
    }
    inputs = {n: s.inputs() for n, s in studies.items()}
    run = digest(
        [json.dumps([recipe, inputs, [s.label for s in sides]], sort_keys=True)]
    )
    return {
        "v": 1,
        "kind": "computed",
        "run": run[:16],
        "made_at": utc_ts(),
        "domains": [s.label for s in sides],
        "recipe": recipe,
        "inputs": inputs,
        "ways": [carries(way, seed) for way in ways],
        "properties": shared_properties(sides, used),
    }


def save(result: dict, domain_dir: Path) -> Path:
    path = domain_dir / "derived" / "transfer" / result["run"] / "report.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".part")
    partial.write_text(json.dumps(result, indent=1, ensure_ascii=False))
    partial.replace(path)
    return path
