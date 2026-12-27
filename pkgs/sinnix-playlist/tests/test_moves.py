from __future__ import annotations

import itertools
import random

import pytest
from sinnix_playlist import moves


def fewest(current, wanted, fixed=frozenset()):
    """The true minimum, by trying every subset that could stay."""
    for size in range(len(current), -1, -1):
        for rows in itertools.combinations(current, size):
            if fixed <= set(rows) and list(rows) == [e for e in wanted if e in rows]:
                return len(current) - size
    raise AssertionError


def test_every_order_of_six_is_reached_with_the_fewest_moves():
    current = list("abcdef")
    for wanted in itertools.permutations(current):
        plan = moves.moves(current, wanted)
        assert moves.states(current, plan)[-1] == list(wanted)
        assert len(plan) == fewest(current, wanted)


def test_a_large_shuffle_moves_no_entry_twice_and_never_repeats_a_state():
    rng = random.Random(3)
    current = [f"e{i}" for i in range(231)]
    wanted = rng.sample(current, len(current))
    plan = moves.moves(current, wanted)
    states = moves.states(current, plan)
    assert states[-1] == wanted
    assert len({m.entry for m in plan}) == len(plan)
    assert len({tuple(s) for s in states}) == len(states)


def test_entries_nobody_asked_about_are_never_moved():
    current = ["a", "hidden:0", "b", "c", "hidden:1", "d"]
    plan = moves.moves(current, ["d", "c", "b", "a"])
    result = moves.states(current, plan)[-1]
    assert [e for e in result if "hidden" not in e] == ["d", "c", "b", "a"]
    assert not any("hidden" in m.entry for m in plan)


@pytest.mark.parametrize(
    "current, wanted", [(["a", "a"], ["a"]), (["a"], ["b"]), (["a"], ["a", "a"])]
)
def test_an_order_that_repeats_or_invents_entries_is_refused(current, wanted):
    with pytest.raises(ValueError):
        moves.moves(current, wanted)


def test_with_fixed_entries_the_order_arrives_with_the_fewest_moves():
    rng = random.Random(8)
    for _ in range(300):
        n = rng.randrange(1, 8)
        current = [f"e{i}" for i in range(n)]
        fixed = set(rng.sample(current, rng.randrange(0, min(n, 3) + 1)))
        wanted = moves.settle(rng.sample(current, n), current, fixed)
        plan = moves.moves(current, wanted, fixed)
        assert moves.states(current, plan)[-1] == wanted
        assert not {m.entry for m in plan} & fixed
        # A move can turn out unneeded once the others are done.
        assert len(plan) <= fewest(current, wanted, fixed)


def test_fixed_entries_keep_their_place_in_a_new_order():
    placed = moves.around(["d", "c", "b", "a"], ["a", "b", "c", "d"], {"b"})
    assert placed == ["d", "b", "c", "a"]
    with pytest.raises(ValueError, match="change places"):
        moves.moves(["a", "b"], ["b", "a"], {"a", "b"})
