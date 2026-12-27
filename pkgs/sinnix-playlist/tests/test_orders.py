"""Orders from a planted taste. Every answer here is simulated."""

from __future__ import annotations

import numpy as np
import pytest
from rank_core import Item, Store
from sinnix_playlist import orders, preview
from sinnix_rank_learn.model import Fit
from sinnix_rank_learn.study import Study


def rows(count, maker=lambda k: k % 5):
    out = [
        {
            "id": f"e{k}",
            "name": f"v{k}#1",
            "video": f"v{k}",
            "title": f"Song {k}",
            "channel": f"Channel {maker(k)}",
            "state": "ok",
            "position": k,
        }
        for k in range(count)
    ]
    return out, {r["video"]: {"channel": r["channel"]} for r in out}


def model(worth, spread=0.1):
    ids = [f"v{k}" for k in range(len(worth))]
    return Fit(ids, np.array(worth, float), spread**2 * np.eye(len(ids)), 0, 0, {})


def names(order):
    return [n.split("#")[0] for n in order.entries]


def test_strict_puts_the_best_first():
    entries, videos = rows(4)
    order = orders.arrange(entries, model([1, 4, 2, 3]), "strict", videos)
    assert names(order) == ["v1", "v3", "v2", "v0"]


def test_what_is_not_known_changes_nothing():
    entries, videos = rows(12)
    unsure = model(np.random.default_rng(0).normal(size=12) / 10, spread=2.0)
    order = orders.arrange(entries, unsure, "tiers", videos)
    assert names(order) == [r["video"] for r in entries]
    assert orders.cost(entries, order)["moves"] == 0
    strict = orders.arrange(entries, unsure, "strict", videos)
    assert orders.cost(entries, strict)["moves"] > 3


def test_a_clear_difference_makes_a_tier_and_the_order_inside_stays():
    entries, videos = rows(6)
    order = orders.arrange(entries, model([0, 5, 0.01, 5.02, 0, 5]), "tiers", videos)
    assert order.tiers == [["v1", "v3", "v5"], ["v0", "v2", "v4"]]


def test_variety_and_novelty_never_move_a_video_to_another_tier():
    entries, videos = rows(24, maker=lambda k: k // 4)
    worth = [3.0 if k < 12 else 0.0 for k in range(24)]
    tiers = orders.arrange(entries, model(worth), "tiers", videos)
    seen = {"v0": {"last": "2026-12-01", "seconds": 9}, "v3": {"last": "2026-01-01"}}
    for kind in ("variety", "novelty"):
        other = orders.arrange(entries, model(worth), kind, videos, seen)
        assert [set(t) for t in other.tiers] == [set(t) for t in tiers.tiers]
    varied = orders.arrange(entries, model(worth), "variety", videos)
    fit = model(worth)
    assert orders.quality(tiers, fit, videos)["same_maker_in_a_row"] == 18
    assert orders.quality(varied, fit, videos)["same_maker_in_a_row"] == 0
    fresh = orders.arrange(entries, model(worth), "novelty", videos, seen)
    assert fresh.tiers[0][-2:] == ["v3", "v0"]


def test_one_maker_alone_does_not_stop_variety():
    entries, videos = rows(5, maker=lambda k: 0)
    order = orders.arrange(entries, model([0] * 5), "variety", videos)
    assert sorted(names(order)) == [f"v{k}" for k in range(5)]


@pytest.mark.parametrize("kind", orders.KINDS)
def test_every_entry_stays_and_only_copies_go_last(kind):
    entries, videos = rows(5)
    entries.insert(1, entries[4] | {"id": "again"})
    entries[-1]["name"] = "v4#2"
    entries.insert(
        0, entries[0] | {"video": "gone", "name": "gone#1", "state": "private"}
    )
    order = orders.arrange(entries, model([0, 1, 2, 3, 4]), kind, videos)
    assert sorted(order.entries) == sorted(r["name"] for r in entries)
    # YouTube does not move an entry whose video is gone, so it stays first.
    assert order.entries[0] == "gone#1" and order.entries[-1] == "v4#2"
    assert order.tail == 1 and order.fixed == {"gone#1"}
    if kind == "tiers":
        assert list(preview.heads(order))[0] == 1


@pytest.fixture()
def study(tmp_path):
    """A taste that is one number per video, asked about at random."""
    rng = np.random.default_rng(4)
    store = Store(tmp_path)
    worth = rng.normal(size=60) * 2
    store.add_items(
        [
            Item(f"v{k}", f"Song {k}", {"features": {"x": float(w)}, "family": f"f{k}"})
            for k, w in enumerate(worth)
        ]
    )
    for _ in range(150):
        a, b = rng.choice(60, 2, replace=False)
        won = a if rng.random() < 1 / (1 + np.exp(worth[b] - worth[a])) else b
        store.record_comparison(
            [f"v{a}", f"v{b}"], winner=f"v{won}", provenance={"arm": "random"}
        )
    return Study("test", tmp_path)


def test_orders_are_tested_on_answers_they_were_not_made_from(study):
    found = orders.tested(study)
    said = found["tiers_right"] + found["tiers_wrong"]
    assert found["answers"] == 150
    assert found["strict_right"] / 150 > 0.65
    assert 20 < said < 150
    # Speaking only where the difference is clear is right more often.
    assert found["tiers_right"] / said > found["strict_right"] / 150


def test_too_few_random_answers_are_not_a_test(study):
    study.data = study.data[:29]
    assert orders.tested(study) is None


def test_the_preview_escapes_titles_and_says_why_there_is_no_order(tmp_path):
    entries, videos = rows(3)
    entries[0]["title"] = "</script><script>alert(1)</script>"
    order = orders.arrange(entries, model([0, 3, 6]), "tiers", videos)
    page = preview.write(
        tmp_path / "p.html", entries, [(order, "2 moves")], "", lambda v: None
    ).read_text()
    assert "<script>alert" not in page and "\\u003c/script>" in page
    assert "Tier 3, 1 video" in page
    empty = preview.write(tmp_path / "q.html", entries, [], "too few", lambda v: None)
    assert "too few" in empty.read_text()
    assert oct(empty.stat().st_mode)[-3:] == "600"
