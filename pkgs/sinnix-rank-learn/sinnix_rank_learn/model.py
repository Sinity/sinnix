"""One preference model: a hidden worth per item, similar for similar items.

The worth of all items has a joint normal prior whose covariance is a kernel,
that is, a table of how alike items are. A choice depends on the difference of
two worths and, if the sides were recorded, on a general pull to one side. The
posterior is Laplace's approximation. The strength of every kernel is chosen by
the marginal likelihood, so a kernel that explains nothing fades to zero.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field

import numpy as np

from .observed import Choice

#: Prior variances tried for a worth difference between two random items.
STRENGTHS = (0.01, 0.1, 0.3, 1.0, 3.0, 10.0, 30.0)
SIDE_VARIANCE = 0.25


def logistic(x):
    return 0.5 * (1 + np.tanh(0.5 * np.asarray(x, float)))


def kernel(rows: np.ndarray, known: np.ndarray | None = None) -> np.ndarray:
    """Similarities scaled so that two random items differ with variance 1.

    An item that is not `known` in this respect is like no other, but just as
    uncertain: a missing input must not look like a perfectly average one.
    """
    rows = np.asarray(rows, float)
    known = np.ones(len(rows), bool) if known is None else np.asarray(known, bool)
    n = int(known.sum())
    rows = np.where(known[:, None], rows - rows[known].sum(0) / max(n, 1), 0.0)
    spread = 2 * (rows**2).sum() / max(n - 1, 1)
    if spread <= 1e-12:
        return np.zeros((len(rows), len(rows)))
    table = rows @ rows.T / spread
    missing = np.flatnonzero(~known)
    table[missing, missing] = np.diag(table)[known].mean()
    return table


def alike_columns(table: np.ndarray) -> list[tuple[np.ndarray, np.ndarray]]:
    """Columns that the same items have a value for, and which items those are."""
    found: dict[bytes, list[int]] = {}
    has = ~np.isnan(table)
    for k in range(table.shape[1]):
        found.setdefault(has[:, k].tobytes(), []).append(k)
    return [(np.array(ks), has[:, ks[0]]) for ks in found.values()]


def gapped_kernel(table: np.ndarray) -> np.ndarray:
    """`kernel` for standardized columns with gaps. Columns with the same gaps
    are taken together, so a missing value does not pass for an average one."""
    out = np.zeros((len(table), len(table)))
    for columns, known in alike_columns(table):
        share = len(columns) / table.shape[1]
        out += share * kernel(np.nan_to_num(table[:, columns]), known)
    return out


def moderated(mean, variance):
    """The chance of a pick when the worth difference is itself uncertain."""
    return logistic(mean / np.sqrt(1 + np.pi * np.asarray(variance) / 8))


@dataclass
class Fit:
    ids: list[str]
    mean: np.ndarray
    covariance: np.ndarray
    side: float
    evidence: float
    strengths: dict[str, float]
    #: What each kernel contributes to every item's mean worth.
    parts: dict[str, np.ndarray] = field(default_factory=dict)
    index: dict[str, int] = field(init=False)

    def __post_init__(self):
        self.index = {item_id: i for i, item_id in enumerate(self.ids)}

    def difference(self, left, right) -> tuple[np.ndarray, np.ndarray]:
        """Mean and variance of the worth of `left` minus that of `right`."""
        a = np.array([self.index[i] for i in np.atleast_1d(left)])
        b = np.array([self.index[i] for i in np.atleast_1d(right)])
        cov = self.covariance
        variance = cov[a, a] + cov[b, b] - 2 * cov[a, b]
        return self.mean[a] - self.mean[b], np.maximum(variance, 0)

    def chance(self, left, right, sided=False) -> np.ndarray:
        mean, variance = self.difference(left, right)
        return moderated(mean + self.side * np.asarray(sided, float), variance)


class _Answers:
    """The choices as arrays, and Laplace's approximation for one prior."""

    def __init__(self, data: list[Choice], index: dict[str, int]):
        self.left = np.array([index[c.left] for c in data])
        self.right = np.array([index[c.right] for c in data])
        self.target = np.array([c.picked_left for c in data])
        self.weight = np.array([c.weight for c in data])
        self.sided = np.array([float(c.sided) for c in data])
        self.pull = SIDE_VARIANCE * np.outer(self.sided, self.sided)

    def between(self, table: np.ndarray) -> np.ndarray:
        """Covariance of the asked worth differences under a prior on worths."""
        cross = table[self.left] - table[self.right]
        return cross[:, self.left] - cross[:, self.right]

    def solve(self, joint: np.ndarray, start: np.ndarray | None = None):
        """The mode for a covariance of differences, and its evidence."""
        joint = joint + self.pull
        eye = np.eye(len(joint))
        f = np.zeros(len(joint)) if start is None else start
        for _ in range(100 if start is None else 25):
            p = logistic(f)
            root = np.sqrt(np.maximum(self.weight * p * (1 - p), 1e-10))
            inside = eye + root[:, None] * joint * root[None, :]
            b = root**2 * f + self.weight * (self.target - p)
            a = b - root * np.linalg.solve(inside, root * (joint @ b))
            new = joint @ a
            # Every step squares the error, so the one after this is not needed.
            done = np.abs(new - f).max() < 1e-5
            f = new
            if done:
                break
        else:
            if start is not None:
                return self.solve(joint - self.pull)
        lower = np.linalg.cholesky(inside)
        p = np.clip(logistic(f), 1e-12, 1 - 1e-12)
        fits = self.target * np.log(p) + (1 - self.target) * np.log(1 - p)
        evidence = (
            (self.weight * fits).sum() - 0.5 * a @ f - np.log(np.diag(lower)).sum()
        )
        return f, a, root, lower, float(evidence)


def _strengths(
    answers: _Answers, kernels: dict[str, np.ndarray], either: list[list[str]]
) -> dict[str, float]:
    """The strengths with the most evidence: a coarse grid, then one at a time.
    A grid over many kernels would take minutes, so those start from its middle.

    The kernels of a group in `either` share one place, so moving it tries each
    of them at every strength. The first is kept unless another is better.
    """
    groups = [found for g in either if (found := [k for k in g if k in kernels])]
    grouped = {k for g in groups for k in g}
    places = [[k] for k in kernels if k not in grouped] + groups
    parts = {k: answers.between(table) for k, table in kernels.items()}
    start = None

    tried = {}

    def evidence(chosen):
        nonlocal start
        if chosen not in tried:
            joint = sum(s * parts[k] for k, s in chosen)
            start, *_, tried[chosen] = answers.solve(joint, start)
        return tried[chosen]

    def better(chosen, best, n):
        """The flattest prior wins a draw, so silence is read as no effect."""
        gain = evidence(chosen) - evidence(best)
        return gain > 1e-6 or (abs(gain) <= 1e-6 and chosen[n][1] < best[n][1])

    best = None
    coarse = STRENGTHS[1::2] if len(places) <= 3 else (0.3,)
    for values in itertools.product(coarse, repeat=len(places)):
        chosen = tuple((p[0], v) for p, v in zip(places, values, strict=True))
        if best is None or evidence(chosen) > evidence(best) + 1e-6:
            best = chosen
    moved = True
    while moved:
        moved = False
        for n, names in enumerate(places):
            middle = STRENGTHS.index(best[n][1])
            for name in names:
                # Away from the present strength, down and then up, until it
                # gets worse.
                here = (*best[:n], (name, STRENGTHS[middle]), *best[n + 1 :])
                for way in (-1, 1):
                    k, last = middle + way, here
                    while 0 <= k < len(STRENGTHS):
                        chosen = (*here[:n], (name, STRENGTHS[k]), *here[n + 1 :])
                        if not better(chosen, last, n):
                            break
                        k, last = k + way, chosen
                    if better(last, best, n):
                        best, moved = last, True
    return dict(best)


def fit(
    ids: list[str],
    kernels: dict[str, np.ndarray],
    data: list[Choice],
    strengths: dict[str, float] | None = None,
    either: list[list[str]] | None = None,
) -> Fit:
    """Fit worths under the named kernels, choosing their strengths if not given.

    Of every group in `either` one kernel is used: the one that explains these
    choices best, or the first if there are none.
    """
    index = {item_id: i for i, item_id in enumerate(ids)}
    zero = np.zeros((len(ids), len(ids)))

    def prior(chosen):
        return sum((s * kernels[k] for k, s in chosen.items()), zero)

    if not data:
        spare = {k for g in either or [] for k in [n for n in g if n in kernels][1:]}
        chosen = strengths or {k: 1.0 for k in kernels if k not in spare}
        return Fit(ids, np.zeros(len(ids)), prior(chosen), 0.0, 0.0, chosen)
    answers = _Answers(data, index)
    strengths = strengths or _strengths(answers, kernels, either or [])
    table = prior(strengths)
    cross = table[answers.left] - table[answers.right]
    _, a, root, lower, evidence = answers.solve(answers.between(table))
    side = SIDE_VARIANCE * float(answers.sided @ a)
    half = np.linalg.solve(lower, root[:, None] * cross)
    split = {
        k: s * ((kernels[k][answers.left] - kernels[k][answers.right]).T @ a)
        for k, s in strengths.items()
    }
    return Fit(
        ids, cross.T @ a, table - half.T @ half, side, evidence, strengths, split
    )


def slopes(
    ids: list[str],
    kernels: dict[str, np.ndarray],
    strengths: dict[str, float],
    data: list[Choice],
    columns: np.ndarray,
) -> list[tuple[float, float]]:
    """How much worth goes with one step in each column by itself, as mean and
    spread, beside what the kernels already explain.

    With a kernel for every item alone, a few much liked items that were shown
    often do not pass for a liking of what they have in common.
    """
    index = {item_id: i for i, item_id in enumerate(ids)}
    answers = _Answers(data, index)
    zero = np.zeros((len(ids), len(ids)))
    base = answers.between(sum((s * kernels[k] for k, s in strengths.items()), zero))
    out = []
    for column in np.asarray(columns, float).T:
        gap = np.nan_to_num(column[answers.left] - column[answers.right])
        _, a, root, lower, _ = answers.solve(base + np.outer(gap, gap))
        half = np.linalg.solve(lower, root * gap)
        out.append((float(gap @ a), float(np.sqrt(max(1 - half @ half, 0)))))
    return out


def expected_information(mean: np.ndarray, variance: np.ndarray) -> np.ndarray:
    """Bits a choice is expected to reveal about the worths (not about itself)."""
    nodes, weights = np.polynomial.hermite_e.hermegauss(21)
    weights = weights / weights.sum()
    p = logistic(mean[:, None] + np.sqrt(variance)[:, None] * nodes[None, :])
    p = np.clip(p, 1e-12, 1 - 1e-12)

    def entropy(q):
        return -(q * np.log2(q) + (1 - q) * np.log2(1 - q))

    return entropy(p @ weights) - entropy(p) @ weights
