"""The fewest single-entry moves that turn one order into another.

A move takes one entry out and puts it back at a position, which is what the
YouTube API offers. Entries that already stand in the wanted order relative to
each other can stay; the largest such group is a longest increasing
subsequence. Every other entry moves once.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from itertools import pairwise


@dataclass(frozen=True)
class Move:
    entry: str
    origin: int
    to: int


def staying(
    current: Sequence[str], wanted: Sequence[str], fixed: Collection[str] = ()
) -> set[str]:
    """The largest set of entries that need not move, with all of `fixed`."""
    rank = {entry: i for i, entry in enumerate(wanted)}
    row = [entry for entry in current if entry in rank]
    held = [(i, rank[entry]) for i, entry in enumerate(row) if entry in fixed]
    if any(a[1] > b[1] for a, b in pairwise(held)):
        raise ValueError("entries that cannot be moved would change places")
    # Whoever stays is on the same side of every fixed entry before and after.
    row = [
        entry
        for i, entry in enumerate(row)
        if all((i < at) == (rank[entry] < to) for at, to in held)
    ]
    ends: list[int] = []
    last: list[int] = []
    before = [-1] * len(row)
    for i, entry in enumerate(row):
        k = bisect_left(ends, rank[entry])
        before[i] = last[k - 1] if k else -1
        if k == len(ends):
            ends.append(rank[entry])
            last.append(i)
        else:
            ends[k], last[k] = rank[entry], i
    kept, i = set(), last[-1] if last else -1
    while i >= 0:
        kept.add(row[i])
        i = before[i]
    return kept


def apply(order: Sequence[str], move: Move) -> list[str]:
    out = [entry for entry in order if entry != move.entry]
    out.insert(move.to, move.entry)
    return out


def around(
    wanted: Sequence[str], current: Sequence[str], fixed: Collection[str]
) -> list[str]:
    """`wanted`, with every fixed entry at the place it has in `current`."""
    out = [entry for entry in wanted if entry not in fixed]
    for at, entry in enumerate(current):
        if entry in fixed:
            out.insert(at, entry)
    return out


def settle(
    wanted: Sequence[str], current: Sequence[str], fixed: Collection[str]
) -> list[str]:
    """`wanted`, with its places for fixed entries filled in today's order, so
    that no fixed entry has to pass another."""
    waiting = iter([entry for entry in current if entry in fixed])
    return [next(waiting) if entry in fixed else entry for entry in wanted]


def moves(
    current: Sequence[str], wanted: Sequence[str], fixed: Collection[str] = ()
) -> list[Move]:
    """Moves for the entries in `wanted`; `fixed` and others are never moved.

    Each entry goes directly behind the one it should follow, so entries that
    cannot be moved stay where the rest leaves them.
    """
    if len(set(current)) != len(current) or len(set(wanted)) != len(wanted):
        raise ValueError("an order names every entry once")
    if missing := set(wanted) - set(current):
        raise ValueError(f"{len(missing)} wanted entries are not in the current order")
    kept, order, out = staying(current, wanted, fixed), list(current), []
    previous = None
    for entry in wanted:
        if entry not in kept:
            origin = order.index(entry)
            rest = order[:origin] + order[origin + 1 :]
            to = rest.index(previous) + 1 if previous is not None else 0
            if to != origin:
                move = Move(entry, origin, to)
                order = apply(order, move)
                out.append(move)
        previous = entry
    return out


def states(current: Sequence[str], steps: Sequence[Move]) -> list[list[str]]:
    """The order after 0, 1, 2 ... moves."""
    out = [list(current)]
    for step in steps:
        out.append(apply(out[-1], step))
    return out
