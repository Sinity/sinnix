"""A planted preference is found on families never seen; noise is not."""

from __future__ import annotations

import numpy as np
import pytest
from sinnix_rank_learn import evaluate, explain, model
from sinnix_rank_learn.observed import Choice


def chosen(left, right, value=1.0, **more):
    return Choice(f"{left}-{right}", "2026-01-01T00:00:00Z", left, right, value, **more)


def test_without_kernels_every_chance_is_even():
    fit = model.fit(["a", "b"], {}, [chosen("a", "b")])
    assert fit.chance("a", "b")[0] == pytest.approx(0.5)


def test_items_alone_reproduce_a_pairwise_order():
    data = [chosen("a", "b"), chosen("b", "c"), chosen("a", "c"), chosen("c", "d")]
    fit = model.fit(list("abcd"), {"own": 0.5 * np.eye(4)}, data, {"own": 3.0})
    assert list(np.argsort(-fit.mean)) == [0, 1, 2, 3]
    assert (np.diag(fit.covariance) < 1.5).all()


def test_a_pull_to_one_side_is_not_taken_for_worth():
    ids = [f"i{k}" for k in range(40)]
    data = [chosen(ids[k], ids[k + 1]) for k in range(39)]
    fit = model.fit(ids, {"own": 0.5 * np.eye(40)}, data, {"own": 1.0})
    assert fit.side > 0.8
    assert fit.chance("i5", "i20", sided=True)[0] > fit.chance("i5", "i20")[0]


def test_a_tie_moves_two_items_together():
    ids, own = ["a", "b"], {"own": 0.5 * np.eye(2)}
    apart = model.fit(ids, own, [chosen("a", "b")], {"own": 3.0})
    tied = model.fit(ids, own, [chosen("a", "b"), chosen("a", "b", 0.5)], {"own": 3.0})
    assert 0 < tied.mean[0] - tied.mean[1] < apart.mean[0] - apart.mean[1]


def test_information_is_highest_where_the_answer_is_open_and_the_worth_unknown():
    gain = model.expected_information(
        np.array([0.0, 0.0, 6.0]), np.array([4.0, 0.01, 4.0])
    )
    assert gain[0] > 10 * gain[1] and gain[0] > 3 * gain[2]


def test_a_block_never_trains_on_itself(monkeypatch):
    ids = [f"i{k}" for k in range(60)]
    families = {i: i for i in ids}
    rng = np.random.default_rng(1)
    data = [
        chosen(*(ids[j] for j in rng.choice(60, 2, replace=False))) for _ in range(200)
    ]
    seen = []
    real = evaluate._predict
    monkeypatch.setattr(
        evaluate, "_predict", lambda *a: seen.append((a[1], a[2])) or real(*a)
    )
    chance = evaluate.unseen_predictions(ids, {"own": 0.5 * np.eye(60)}, data, families)
    block = {i: evaluate.block_of(i) for i in ids}
    for test, train in seen:
        held = {block[i] for k in test for i in data[k].pair}
        assert len(held) <= 2
        assert not held & {block[i] for c in train for i in c.pair}
    # Every choice is scored once, across blocks as well as within one.
    assert sorted(k for test, _ in seen for k in test) == list(range(200))
    assert not np.isnan(chance).any()


def test_a_planted_taste_is_predicted_and_beats_unrelated_features(world):
    study = world(taste="vector").sitting(220, arm="random")
    computed = study.computed()
    models = computed["models"]
    vector = next(name for name in models if name.startswith("qwen"))
    assert models[vector]["verdict"] == "predicts unseen families"
    assert models["features"]["verdict"] == "no better than guessing"
    assert computed["vectors_against_features"][vector]["reading"] == "first is better"
    assert computed["properties"][0]["property"] == "fog"
    counted = computed["properties"][0]["counted"]
    assert counted["in_that_direction"] > counted["clear_differences"] * 0.7
    assert counted["counterexamples"], "the exceptions are shown as well"
    curve = computed["learning_curve"]["points"]
    assert curve[-1]["bits_saved"] > curve[0]["bits_saved"]


def test_features_win_when_the_taste_is_in_a_feature(world):
    computed = world(taste="number", seed=4).sitting(220, arm="random").computed()
    (against,) = computed["vectors_against_features"].values()
    assert against["reading"] == "second is better"
    assert computed["properties"][0]["property"] == "number 0"


@pytest.mark.parametrize("seed", range(4))
def test_random_choices_give_no_claim(world, seed):
    computed = (
        world(taste="none", seed=seed).sitting(120, arm="random", seed=seed).computed()
    )
    verdicts = {m["verdict"] for m in computed["models"].values()}
    assert verdicts <= {"no better than guessing", "too few choices"}


def test_the_luckiest_of_many_properties_is_not_a_finding():
    """Searching 40 properties, random answers yield a claim in about 1 of 20."""
    rng = np.random.default_rng(0)
    ids = [f"i{k}" for k in range(60)]
    index = {name: k for k, name in enumerate(ids)}
    names = [f"p{k}" for k in range(40)]
    claims, found = 0, 0
    for _ in range(60):
        table = rng.normal(size=(60, 40))
        pairs = [rng.choice(60, 2, replace=False) for _ in range(100)]

        def answers(liking, pairs=pairs, table=table):
            gap = [liking * (table[a, 0] - table[b, 0]) for a, b in pairs]
            left = rng.random(100) < 1 / (1 + np.exp(-np.array(gap)))
            return [
                Choice(str(k), "2026-01-01T00:00:00Z", ids[a], ids[b], float(x))
                for k, ((a, b), x) in enumerate(zip(pairs, left, strict=True))
            ]

        def solid(data, table=table):
            return explain.beyond_chance(names, table, index, data, rounds=300)

        claims += bool(solid(answers(0.0)))
        found += solid(answers(1.5)).get("p0") == 1
    assert claims <= 8, "expected 3 of 60"
    assert found >= 55


def test_few_choices_give_no_claim(world):
    computed = world().sitting(12, arm="random").computed()
    assert computed == {
        "kind": "computed",
        "status": "too few choices",
        "have": 12,
        "need": 30,
    }


def test_repeats_measure_consistency():
    first = [chosen(f"a{k}", f"b{k}") for k in range(20)]
    again = [
        Choice(
            f"r{k}",
            "2026-01-02T00:00:00Z",
            f"b{k}",
            f"a{k}",
            0.0 if k < 18 else 1.0,
            repeat_of=f"a{k}-b{k}",
        )
        for k in range(20)
    ]
    found = evaluate.reliability(first + again)
    assert (found["repeats"], found["same_answer"]) == (20, 18)
    assert 0.9 < found["best_possible_accuracy"] < 1


def test_errors_are_only_named_when_chance_cannot_explain_them():
    rng = np.random.default_rng(3)
    ids = [f"i{k}" for k in range(80)]
    index = {i: k for k, i in enumerate(ids)}
    table = rng.normal(size=(80, 30))
    names = [f"p{k}" for k in range(30)]
    pairs = [rng.choice(80, 2, replace=False) for _ in range(120)]
    even = np.full(120, 0.5)
    noise = [chosen(ids[a], ids[b], float(rng.random() < 0.5)) for a, b in pairs]
    assert explain.missed(names, table, index, noise, even, set())["properties"] == []
    planted = [
        chosen(ids[a], ids[b], float(table[a, 7] > table[b, 7])) for a, b in pairs
    ]
    found = explain.missed(names, table, index, planted, even, set())
    assert found["properties"][0]["property"] == "p7"
