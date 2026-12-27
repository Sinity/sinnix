"""Matched prompts, controls and what may be claimed. All answers are simulated."""

from __future__ import annotations

import json

import numpy as np
import pytest
from conftest import World, write_run
from rank_core import Item
from sinnix_rank_learn import contrasts, evaluate, explain, images, model, represent
from sinnix_rank_learn.contrasts import Contrast
from sinnix_rank_learn.observed import Choice
from sinnix_rank_learn.represent import Vectors, slug
from sinnix_rank_learn.study import ALONE, Study

RNG = np.random.default_rng


def space(items=80, dims=12, seed=0):
    """Items and, for each of eight contrasts, three wordings of one direction."""
    rng = RNG(seed)
    rows = rng.normal(size=(items, dims))
    common = 5 * rng.normal(size=dims)
    said, asked = {}, []
    for k in range(8):
        away = np.eye(dims)[k]
        pairs = []
        for w in range(3):
            more, less = f"more {k} {w}", f"less {k} {w}"
            jitter = 0.2 * rng.normal(size=(2, dims))
            said[slug(more)] = common + away + jitter[0]
            said[slug(less)] = common - away + jitter[1]
            pairs.append((more, less))
        asked.append(Contrast(f"contrast {k}", tuple(pairs)))
    return rows, said, asked


def test_a_contrast_reads_the_direction_its_wordings_share():
    rows, said, asked = space()
    known = np.arange(len(rows)) < 70
    names, table, checks = contrasts.read(asked, rows, known, Vectors("m", [], said))
    assert names == [f"contrast {k}" for k in range(8)]
    for k in range(8):
        assert np.corrcoef(table[known, k], rows[known, k])[0, 1] > 0.9
    assert np.isnan(table[~known]).all()
    assert all(c["agreement"] > 0.6 and c["used"] for c in checks.values())


def test_wordings_that_disagree_are_not_used():
    rows, said, asked = space()
    for w in range(3):
        said[slug(f"more 0 {w}")] = said[slug(f"more {w + 1} 0")]
        said[slug(f"less 0 {w}")] = said[slug(f"less {w + 1} 0")]
    names, _, checks = contrasts.read(
        asked, rows, np.ones(len(rows), bool), Vectors("m", [], said)
    )
    assert "contrast 0" not in names and len(names) == 7
    assert not checks["contrast 0"]["used"]
    assert checks["contrast 0"]["agreement"] < checks["contrast 0"]["needed"]


def test_a_contrast_must_follow_the_measurement_it_names():
    rows, said, asked = space()
    asked = [
        Contrast("right", asked[0].pairs, "a"),
        Contrast("reversed", asked[1].pairs, "b"),
        Contrast("unmeasured", asked[2].pairs, "nowhere"),
    ]
    measured = {"a": np.exp(rows[:, 0]), "b": -rows[:, 1]}
    names, _, checks = contrasts.read(
        asked, rows, np.ones(len(rows), bool), Vectors("m", [], said), measured
    )
    assert names == ["right", "unmeasured"]
    assert checks["right"]["measured"]["correlation"] > 0.9
    assert checks["reversed"]["measured"]["interval"][1] < 0


def test_the_shipped_pairs_are_matched_and_name_real_measurements(tmp_path):
    found = contrasts.load(tmp_path, {"a": Item("a", "A", {"image": "a.jpg"})})
    assert len({c.name for c in found}) == len(found) >= 15
    assert all(len(c.pairs) == 3 for c in found)
    from PIL import Image

    measured = images.picture_features(Image.new("RGB", (64, 36), "red"))
    assert {c.measured for c in found} - {None} <= set(measured)
    assert sum(c.measured is not None for c in found) >= 5
    said = contrasts.phrases(found)
    assert len({slug(p) for p in said}) == len(said) == 6 * len(found)


def test_a_domain_can_state_its_own_and_one_wording_is_not_enough(tmp_path):
    path = tmp_path / "contrasts.json"
    row = {"name": "fast", "pairs": [["fast", "slow"], ["quick", "calm"]]}
    path.write_text(json.dumps([row | {"inputs": ["sound"]}]))
    assert contrasts.load(tmp_path, {})[0].inputs == ("sound",)
    path.write_text(json.dumps([row | {"pairs": [["fast", "slow"]]}]))
    with pytest.raises(ValueError, match="two wordings"):
        contrasts.load(tmp_path, {})


def test_contrasts_join_the_properties_of_the_input_they_ask(world):
    w = world(families=30)
    rows = [
        {"name": f"way {k}", "pairs": [["fog", "neon"], ["fog", "castle"]]}
        for k in range(2)
    ]
    (w.dir / "contrasts.json").write_text(json.dumps(rows))
    found = Study("test", w.dir)
    names, table = found.properties
    assert "way 0" in names and "fog" in names
    assert table.shape == (90, len(names))
    assert set(found.prompts[2]) == {"way 0", "way 1"}
    jobs = represent.embedding_jobs(found.items, found.phrases)
    assert jobs[slug("neon")] == {"slot": "query", "text": "neon"}


def test_a_contrast_is_only_asked_of_the_inputs_it_names():
    rows = [
        Contrast("a", (("x", "y"), ("z", "w")), inputs=("sound",)),
        Contrast("b", (("x", "y"), ("z", "w"))),
    ]
    assert [c.name for c in contrasts.asked_of(rows, "sound")] == ["a", "b"]
    assert [c.name for c in contrasts.asked_of(rows, "frames")] == ["b"]


# Values that are missing.
def test_a_missing_value_does_not_pass_for_an_average_one():
    rng = RNG(4)
    table = rng.normal(size=(40, 3))
    table[10:, 2] = np.nan
    table = represent.standardize(table)
    whole = model.gapped_kernel(table)
    assert np.linalg.eigvalsh(whole).min() > -1e-9
    # Two items without the third value are compared by the other two only.
    both = model.kernel(table[:, :2])
    off = ~np.eye(40, dtype=bool)[10:, 10:]
    assert np.allclose(whole[10:, 10:][off], (2 / 3 * both)[10:, 10:][off])
    full = represent.standardize(rng.normal(size=(40, 3)))
    assert np.allclose(model.gapped_kernel(full), model.kernel(full))


def test_what_few_items_have_is_an_input_of_its_own(world):
    w = world(families=30)
    items = w.store.load_items()

    def restate(few):
        w.store.add_items(
            [
                Item(
                    i,
                    item.label,
                    item.meta
                    | {
                        "features": item.meta["features"]
                        | (
                            {
                                "tempo": float(k % 7),
                                "bass": float(k % 5),
                                "cuts": 1.0 * k,
                            }
                            if k < few
                            else {}
                        )
                    },
                )
                for k, (i, item) in enumerate(items.items())
            ]
        )
        return Study("test", w.dir)

    (w.dir / "domain.json").write_text('{"separate": true}')
    found = restate(20)
    assert "bass, cuts and 1 more" in found.kernels and "features" in found.kernels
    assert found.has("bass, cuts and 1 more").sum() == 20
    assert found.has("features").all()
    w.store.items_path.write_text("")
    found = restate(4)
    assert "bass, cuts and 1 more" not in found.kernels
    assert found.scarce["bass, cuts and 1 more"] == 4


# Controls.
def test_a_control_is_read_as_a_number_a_label_or_how_often():
    items = {
        "a": Item("a", "A", {"channel": "x", "met": {"times": 9, "sure": 1.0}}),
        "b": Item("b", "B", {"channel": "y", "met": {"times": 0, "sure": 1.0}}),
        "c": Item("c", "C", {"channel": "x", "met": {"times": 9, "sure": 0.1}}),
        "d": Item("d", "D", {"features": {"length": 3.0}}),
        "e": Item("e", "E", {"features": {"length": 5.0}}),
    }
    rows, known = represent.control_rows(items, "channel")
    assert known.tolist() == [True, True, True, False, False]
    assert (rows[0] == rows[2]).all() and (rows[0] != rows[1]).any()
    rows, known = represent.control_rows(items, "met")
    assert known.sum() == 3
    assert rows[0, 0] > rows[2, 0] > 0 > rows[1, 0]
    rows, known = represent.control_rows(items, "length")
    assert known.sum() == 2 and np.allclose(rows[3:, 0], [-1, 1])
    assert represent.control_rows(items, "nothing") is None


@pytest.fixture()
def swayed(world):
    """Picks follow the channel, and one channel happens to be high in number 0."""

    def make(controls):
        w = world(f"d{len(controls)}", taste="none", families=60, each=2)
        channel = np.arange(120) // 2 % 6
        items = w.store.load_items()
        w.store.add_items(
            [
                Item(
                    i,
                    item.label,
                    item.meta
                    | {"channel": f"c{channel[k]}"}
                    | {
                        "features": item.meta["features"]
                        | {"number 0": float(w.numbers[k, 0] + 3 * (channel[k] == 0))}
                    },
                )
                for k, (i, item) in enumerate(items.items())
            ]
        )
        w.worth = 4.0 * (channel == 0)
        settings = {"controls": controls, "near_copies": False}
        (w.dir / "domain.json").write_text(json.dumps(settings))
        return w.sitting(200, arm="random")

    return make


def test_what_a_control_explains_is_not_claimed_as_a_taste(swayed):
    found = swayed(["channel"])
    report = found.computed()
    assert not any(r["clear"] for r in report["properties"])
    assert not any(r["property"].startswith("channel") for r in report["properties"])
    assert report["controls"] == ["channel"]
    assert "controls only" in report["models"]
    assert report["models"]["features"]["over_controls"]["reading"] != "first is better"
    # Left unsaid, the channel would pass for a liking of number 0.
    own = {ALONE: found._own}
    column = found.level("number 0")[:, None]
    lows = []
    for beside in (own, own | found.controls):
        strengths = model.fit(found.ids, beside, found.data).strengths
        step, spread = model.slopes(found.ids, beside, strengths, found.data, column)[0]
        lows.append(step - 1.96 * spread)
    assert lows[0] > 0 > lows[1]


def test_two_much_shown_favourites_are_not_a_liking_of_what_they_share():
    ids = [f"i{k}" for k in range(60)]
    own = {ALONE: 0.5 * np.eye(60)}

    def low(liked, strengths=None):
        """The least a step is worth when the first `liked` items always win."""
        column = represent.standardize((np.arange(60) < liked)[:, None].astype(float))
        data = [
            Choice(f"c{k}", "t", ids[k % liked], ids[30 + k % 30], 1.0)
            for k in range(58)
        ]
        strengths = strengths or model.fit(ids, own, data).strengths
        step, spread = model.slopes(ids, own, strengths, data, column)[0]
        return step - 1.96 * spread

    assert low(2) < 0 < low(30)
    # Without a worth of their own the two would have carried the claim.
    assert low(2, {ALONE: 0.01}) > 0


def test_a_changed_prompt_or_control_makes_a_report_out_of_date(world):
    w = world(families=30)
    w.sitting(5, arm="random")
    found = Study("test", w.dir)
    report = found.report()
    assert found.standing(report)["state"] == "current"
    (w.dir / "domain.json").write_text('{"question": "Another wording?"}')
    assert Study("test", w.dir).standing(report)["state"] == "current"
    (w.dir / "domain.json").write_text('{"controls": ["pool"]}')
    assert Study("test", w.dir).standing(report)["recipe_changed"]
    (w.dir / "domain.json").unlink()
    row = {"name": "way", "pairs": [["fog", "neon"], ["fog", "castle"]]}
    (w.dir / "contrasts.json").write_text(json.dumps([row]))
    assert Study("test", w.dir).standing(report)["recipe_changed"]


# What was found without looking.
def test_a_property_is_confirmed_on_choices_it_was_not_chosen_with(world):
    w = world(taste="number", strength=2.5)
    row = next(
        r
        for r in w.sitting(200, arm="random").computed()["properties"]
        if r["property"] == "number 0"
    )
    seen = row["on_unseen"]
    assert row["clear"] and seen["choices"] >= 30
    assert seen["share_interval"][0] > 0.5


def test_the_held_out_count_never_uses_its_own_choices(monkeypatch):
    rng = RNG(3)
    ids = [f"i{k}" for k in range(50)]
    blocks = {i: k % 5 for k, i in enumerate(ids)}
    table = rng.normal(size=(50, 4))
    data = []
    for k in range(150):
        a, b = rng.choice(50, 2, replace=False)
        data.append(Choice(f"c{k}", "t", ids[a], ids[b], float(rng.random() < 0.5)))
    index = {i: k for k, i in enumerate(ids)}
    sizes = []
    real = explain.sparse_fit
    monkeypatch.setattr(
        explain, "sparse_fit", lambda x, *a: sizes.append(len(x)) or real(x, *a)
    )
    chance, counts = explain.on_unseen(list("abcd"), table, index, data, blocks)
    assert max(sizes) < len(data)
    assert np.isfinite(chance).sum() > 100
    # Picks at random are not confirmed.
    assert all(r["share_interval"][0] < 0.6 for r in counts.values())


def test_the_rows_of_one_answer_are_no_independent_evidence():
    one = [Choice("c", "t", "a", f"b{k}", 1.0) for k in range(40)]
    many = [Choice(f"c{k}", "t", "a", f"b{k}", 1.0) for k in range(40)]
    assert len(evaluate._clusters(one)) == 1 and len(evaluate._clusters(many)) == 40
    chance = np.full(40, 0.9)
    assert evaluate.verdict(evaluate.score(chance, one)) == "too few choices"
    assert evaluate.verdict(evaluate.score(chance, many)) != "too few choices"
    flat = np.full(40, 0.5)
    assert evaluate.compare(chance, flat, one)["reading"] == "too few choices"


__all__ = ["World"]


# Several models for one input.
def test_each_contrast_is_read_by_the_model_that_reads_it_best():
    rows, said, asked = space()
    asked = [
        Contrast("measured", asked[0].pairs, "a"),
        *[Contrast(c.name, c.pairs) for c in asked[1:]],
    ]
    measured = {"a": rows[:, 0]}
    known = np.ones(len(rows), bool)
    # The other model hears nothing of the first contrast.
    deaf = rows.copy()
    deaf[:, 0] = RNG(9).normal(size=len(rows))
    readings = {
        name: contrasts.read(
            asked, table, known, Vectors(name, [], said), measured, tries=2
        )
        for name, table in (("deaf", deaf), ("good", rows))
    }
    assert "measured" not in readings["deaf"][0]
    names, columns, checks = contrasts.best(readings)
    assert "measured" in names and checks["measured"]["read_by"] == "good"
    assert np.corrcoef(columns[names.index("measured")], rows[:, 0])[0, 1] > 0.9
    assert list(checks) == [c.name for c in asked]


def test_more_models_to_pick_from_raise_the_bar():
    rows, said, asked = space()
    known = np.ones(len(rows), bool)
    one, many = (
        contrasts.read(asked, rows, known, Vectors("m", [], said), tries=n)[2]
        for n in (1, 5)
    )
    assert all(many[k]["needed"] >= one[k]["needed"] for k in one)
    assert any(many[k]["needed"] > one[k]["needed"] for k in one)


def two_encoders(seed=3, families=60):
    """Choices that follow one table, and another that knows nothing of them."""
    rng = RNG(seed)
    good, useless = rng.normal(size=(2, families, 6))
    ids = [f"i{k}" for k in range(families)]
    groups = {i: f"f{k}" for k, i in enumerate(ids)}
    by = {}
    for k, i in enumerate(ids):
        by.setdefault(evaluate.block_of(groups[i]), []).append(k)
    data = []
    for n in range(120):
        block = by[sorted(by)[n % len(by)]]
        a, b = rng.choice(block, 2, replace=False)
        chance = 1 / (1 + np.exp(3 * (good[b, 0] - good[a, 0])))
        data.append(Choice(f"c{n}", "", ids[a], ids[b], float(rng.random() < chance)))
    kernels = {"useless": model.kernel(useless), "good": model.kernel(good)}
    return ids, kernels | {ALONE: 0.5 * np.eye(families)}, data, groups


def test_the_fit_uses_the_model_that_explains_the_choices():
    ids, kernels, data, _ = two_encoders()
    either = [["useless", "good"]]
    assert set(model.fit(ids, kernels, data, None, either).strengths) == {"good", ALONE}
    # Before any choice it is the preferred one.
    first = model.fit(ids, kernels, [], None, either).strengths
    assert set(first) == {"useless", ALONE}


def test_picking_a_model_along_the_way_is_as_good_as_trying_each():
    for seed in range(4):
        ids, kernels, data, _ = two_encoders(seed)
        found = model.fit(ids, kernels, data, None, [["useless", "good"]])
        each = [
            model.fit(ids, {k: kernels[k] for k in (name, ALONE)}, data)
            for name in ("useless", "good")
        ]
        best = max(each, key=lambda f: f.evidence)
        assert found.strengths == best.strengths
        assert found.evidence == pytest.approx(best.evidence, abs=1e-6)


def test_a_held_out_answer_has_no_say_in_which_model_predicts_it():
    ids, kernels, data, groups = two_encoders()
    either = [["useless", "good"]]
    held = {evaluate.block_of(groups[data[0].left])}
    inside = [evaluate.block_of(groups[c.left]) in held for c in data]
    other = [
        Choice(c.id, c.at, c.left, c.right, 1 - c.picked_left) if turned else c
        for c, turned in zip(data, inside, strict=True)
    ]
    chances = [
        evaluate.unseen_predictions(ids, kernels, d, groups, either=either)
        for d in (data, other)
    ]
    assert np.allclose(chances[0][inside], chances[1][inside])
    alone = {k: t for k, t in kernels.items() if k != "useless"}
    best = evaluate.unseen_predictions(ids, alone, data, groups)
    assert np.allclose(chances[0], best)


def test_each_input_uses_the_model_that_is_good_at_it(world):
    """One model hears well and sees nothing, the other the reverse."""
    w = world(families=60)
    rng = RNG(5)
    items = w.store.load_items()
    w.store.add_items(
        [
            Item(
                i,
                item.label,
                item.meta | {"fragments": {"sound": f"s-{i}", "frames": f"f-{i}"}},
            )
            for i, item in items.items()
        ]
    )
    half = w.latent.shape[1] // 2
    inputs = {"s": w.latent[:, :half], "f": w.latent[:, half:]}
    for name, good_at in (("ear", "s"), ("eye", "f")):
        rows = {}
        for part, table in inputs.items():
            seen = table if part == good_at else rng.normal(size=table.shape)
            rows |= {f"{part}-{i}": seen[k] for k, i in enumerate(items)}
        write_run(w.dir / "derived" / "vectors", name, rows)
    (w.dir / "domain.json").write_text('{"separate": true}')
    w.worth = 3.0 * (w.latent[:, 0] + w.latent[:, half])
    study = w.sitting(90, arm="random")
    assert sorted(len(g) for g in study.either) == [2, 2]
    used = [k for k in study.fit().strengths if k in study.vectors]
    assert {study.input_of[k]: study.vector_runs[k].name for k in used} == {
        "sound": "ear@01234567",
        "frames": "eye@01234567",
    }
    found = study.report()["computed"]
    assert {"everything", *(f"all but {k}" for k in used)} <= set(found["models"])
    assert set(used) <= set(found["inputs"])
