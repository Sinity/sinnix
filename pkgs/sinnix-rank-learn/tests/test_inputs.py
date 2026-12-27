"""Items with several inputs, some of them missing, in domains that ask one
question at a time about the same things. Every answer here is simulated."""

from __future__ import annotations

import json
import random

import numpy as np
import pytest
from conftest import World, write_run
from rank_core import Item, Store
from sinnix_rank_learn import evaluate, model, represent, study, words
from sinnix_rank_learn.ask import Asker
from sinnix_rank_learn.observed import Choice, cite, content_id, export
from sinnix_rank_learn.study import ALONE, Study


def configure(world, **settings):
    (world.dir / "domain.json").write_text(json.dumps(settings))


def restate(world, change):
    """Register every item again with `change(k, meta)` applied."""
    items = world.store.load_items()
    world.store.add_items(
        [
            Item(id=i, label=item.label, meta=change(k, dict(item.meta)))
            for k, (i, item) in enumerate(items.items())
        ]
    )


def picked(left, right, winner, n):
    return Choice(f"c{n}", "2026-01-01T00:00:00Z", left, right, float(winner == left))


# Missing inputs.
def test_an_item_without_an_input_is_like_no_other_but_no_surer():
    rows = np.random.default_rng(0).normal(size=(40, 5))
    known = np.arange(40) < 30
    table = model.kernel(rows, known)
    assert np.allclose(table[:30, :30], model.kernel(rows[:30]))
    off = table[30:] - np.diag(np.diag(table))[30:]
    assert not off.any()
    assert np.allclose(np.diag(table)[30:], np.diag(table)[:30].mean())
    assert np.linalg.eigvalsh(table).min() > -1e-9


def test_filling_in_a_missing_row_changes_nothing():
    rows = np.random.default_rng(1).normal(size=(20, 4))
    known = np.arange(20) < 15
    other = rows.copy()
    other[15:] = 1e6
    assert np.allclose(model.kernel(rows, known), model.kernel(other, known))


@pytest.fixture()
def partly(world):
    """The taste is in a sound that only two items of three have."""
    w = world(taste="vector", strength=4.0)
    rows = {f"sound-{k}": w.latent[k] for k in range(len(w.latent)) if k % 3}
    noise = np.random.default_rng(5).normal(size=w.latent.shape)
    rows |= {f"text-{k}": noise[k] for k in range(len(w.latent))}
    for old in (w.dir / "derived" / "vectors").iterdir():
        old.rename(w.dir / old.name)
    write_run(w.dir / "derived" / "vectors", "qwen-parts", rows)

    def parts(k, meta):
        found = {"text": f"text-{k}"} | ({"sound": f"sound-{k}"} if k % 3 else {})
        return meta | {"fragments": found, "creator": f"m{k // 6}"}

    restate(w, parts)
    configure(
        w,
        separate=True,
        across=True,
        hold_out=["family", "creator"],
        near_copies=False,
    )
    return w


def test_an_input_is_judged_only_where_both_items_have_it(partly):
    report = partly.sitting(260, arm="random").computed()
    sound = next(v for k, v in report["inputs"].items() if k.startswith("sound"))
    text = next(v for k, v in report["inputs"].items() if k.startswith("text"))
    assert sound["items_with_it"] == 120 and text["items_with_it"] == 180
    assert sound["adds"]["choices"] == sound["choices_with_it"] < 160
    assert sound["adds"]["reading"] == "first is better"
    assert text["adds"]["reading"] != "first is better"
    said = " ".join(line["text"] for line in words._computed(report))
    assert "It adds something the others lack" in said
    assert "all but" not in said


def test_the_report_names_what_it_held_out(partly):
    report = partly.sitting(120, arm="random").computed()
    assert report["held_out"] == "family"
    makers = report["also_held_out"]["creator"]
    assert (makers["groups"], report["families"]) == (30, 60)
    assert set(makers["models"]) == {"everything", "features"}
    said = " ".join(line["text"] for line in words._computed(report))
    assert "With every maker held out whole." in said
    assert "on makers it had not seen" in said


def test_too_few_makers_are_said_to_be_too_few(partly):
    restate(partly, lambda k, meta: meta | {"creator": f"m{k // 60}"})
    report = partly.sitting(120, arm="random").computed()
    assert "models" not in report["also_held_out"]["creator"]
    said = " ".join(line["text"] for line in words._computed(report))
    assert "makers, too few to hold out" in said


def test_an_input_almost_nobody_has_is_reported_and_not_used(partly):
    restate(
        partly,
        lambda k, meta: (
            meta
            | {
                "fragments": {"text": f"text-{k}"}
                | ({"sound": f"sound-{k}"} if k in (1, 2) else {})
            }
        ),
    )
    found = Study("test", partly.dir)
    assert not any(name.startswith("sound") for name in found.kernels)
    assert list(found.scarce.values()) == [2]
    report = partly.sitting(60, arm="random").computed()
    said = " ".join(line["text"] for line in words._inputs(report["inputs"]))
    assert "2 items have it. Only 0 random questions" in said


def test_an_input_in_parts_is_the_mean_of_the_parts_that_have_a_vector():
    table = {"w0": np.array([1.0, 0.0]), "w1": np.array([0.0, 1.0])}
    items = {
        i: Item(i, i, {"fragments": {"sound": ids}})
        for i, ids in {"a": ["w0", "w1"], "b": ["w1", "lost"], "c": ["lost"]}.items()
    }
    rows, known = represent.item_matrix(
        items, represent.Vectors("m", [], table), "sound"
    )
    assert rows[:2].tolist() == [[0.5, 0.5], [0.0, 1.0]]
    assert known.tolist() == [True, True, False]


# Where an item's worth comes from.
def test_the_parts_of_a_worth_add_up_and_blame_nothing_on_a_missing_input(partly):
    found = partly.sitting(150, arm="random")
    fitted = found.fit()
    split = found.split(fitted)
    assert np.allclose(sum(split.values()), fitted.mean)
    sound = next(k for k in split if k.startswith("sound"))
    without = ~found.has(sound)
    assert without.sum() == 60
    assert not split[sound][without].any()


def test_a_liked_exception_is_the_items_own_and_a_liked_kind_is_shared(world):
    w = world(taste="number", strength=4.0)
    configure(w, separate=True, across=True)
    found = w.sitting(200, arm="random")
    split = found.split(found.fit())
    assert np.var(split["features"]) > 3 * np.var(split[ALONE])
    report = found.computed()["known_items"]
    assert report["with_shared"]["bits_saved"] > report["item_alone"]["bits_saved"]


def test_known_items_are_predicted_from_other_pairs_only(monkeypatch):
    ids = [f"i{k}" for k in range(12)]
    rng = np.random.default_rng(2)
    data = [
        picked(a, b, min(a, b, key=lambda i: int(i[1:])), n)
        for n in range(150)
        for a, b in [rng.choice(ids, 2, replace=False)]
    ]
    seen = []
    real = evaluate._predict
    monkeypatch.setattr(
        evaluate, "_predict", lambda *a: seen.append((a[1], a[2])) or real(*a)
    )
    chance = evaluate.known_predictions(ids, {"own": 0.5 * np.eye(12)}, data)
    for test, train in seen:
        assert not {data[k].pair for k in test} & {c.pair for c in train}
    # A strict order of twelve items is recovered from their own record.
    assert evaluate.score(chance, data)["accuracy"] > 0.85


def test_many_kernels_are_weighed_without_trying_every_combination():
    rng = np.random.default_rng(3)
    ids = [f"i{k}" for k in range(60)]
    tables = {f"k{j}": rng.normal(size=(60, 3)) for j in range(6)}
    worth = 3 * tables["k2"][:, 0]
    data = []
    for n in range(200):
        a, b = rng.choice(60, 2, replace=False)
        data.append(
            picked(ids[a], ids[b], ids[a] if worth[a] > worth[b] else ids[b], n)
        )
    kernels = {name: model.kernel(t) for name, t in tables.items()}
    found = model.fit(ids, kernels, data).strengths
    assert max(found, key=found.get) == "k2"
    assert all(v <= 0.3 for k, v in found.items() if k != "k2")


# Identity.
def test_a_stated_id_outlives_a_changed_title_and_both_names_are_exported():
    old = Item("a", "Old title", {"content_id": "video:1"})
    new = Item("a", "New title", {"content_id": "video:1"})
    assert content_id(old) == content_id(new) == "video:1"
    assert cite(old) != cite(new)
    raw = [{"id": "c", "at": "t", "kind": "pair", "set": ["a", "b"], "winner": "a"}]
    row = export("d", {"a": new, "b": Item("b", "B")}, raw, "?")[0]
    assert row["shown_as"] == ["video:1", None]
    assert row["shown"][0] == cite(new)


# Questions.
def test_grouping_by_creator_also_keeps_families_together():
    items = {
        i: Item(i, i, {"family": f, "creator": c})
        for i, f, c in [
            ("a", "1", "x"),
            ("b", "1", "y"),
            ("c", "2", "y"),
            ("d", "3", "z"),
        ]
    }
    assert len(set(represent.families(items, None).values())) == 3
    by_maker = represent.families(items, None, by="creator")
    assert by_maker["a"] == by_maker["b"] == by_maker["c"] != by_maker["d"]


def coverage(count=20, cover=6, **options):
    items = {f"i{k}": Item(f"i{k}", f"I{k}") for k in range(count)}
    families = {i: i for i in items}
    return Asker(items, families, random.Random(1), cover=cover, **options), items


def test_every_item_is_shown_once_before_any_other_question():
    asker, items = coverage()
    asked = set()
    for _ in range(4):
        asker.asked = asked
        question = asker.next()
        assert question["arm"] == "cover" and len(question["set"]) == 6
        asked = asked | {frozenset(question["set"])}
    assert set().union(*asked) == set(items)
    asker.asked = asked
    assert asker.next()["arm"] == "random"


def test_two_questions_in_waiting_do_not_show_the_same_new_items():
    asker, _ = coverage()
    first, second = asker.next(), asker.next()
    assert not set(first["set"]) & set(second["set"])


def test_a_domain_that_wants_one_order_is_asked_across_blocks():
    asker, items = coverage(60, cover=0, across=True)
    assert len({frozenset(asker.block[i] for i in p) for p in asker._pairs(300)}) > 5
    apart, _ = coverage(60, cover=0)
    assert all(apart.block[a] == apart.block[b] for a, b in apart._pairs(300))


def test_items_a_person_does_not_know_are_not_evidence(tmp_path):
    store = Store(tmp_path)
    store.add_items([Item(f"i{k}", f"I{k}") for k in range(4)])
    store.record_comparison(["i0", "i1"], winner="i0")
    store.record_comparison(
        ["i1", "i2"], None, kind="unknown", provenance={"unknown": ["i2"]}
    )
    found = Study("test", tmp_path)
    assert len(found.data) == 1
    assert found.not_known == {"i2"}
    assert found.observed()["not_known"] == 1
    assert "i2" not in {
        c["id"]
        for group in found.discover(found.fit())["groups"].values()
        for c in group
    }
    # Judging it later brings it back.
    store.record_comparison(["i2", "i3"], winner="i2")
    found.reload()
    assert found.not_known == set()


def test_a_pick_among_six_is_one_answer(tmp_path):
    store = Store(tmp_path)
    store.add_items([Item(f"i{k}", f"I{k}") for k in range(60)])
    for k in range(10):
        shown = [f"i{6 * k + n}" for n in range(6)]
        store.record_comparison(shown, winner=shown[0], kind="choice-set")
    found = Study("test", tmp_path)
    assert (len(found.data), found.answers) == (50, 10)
    assert found.computed()["status"] == "too few choices"
    assert found.discover(found.fit())["personal"] is False


def test_an_item_set_aside_is_not_asked_about_but_its_answers_count(tmp_path):
    store = Store(tmp_path)
    store.add_items([Item(f"i{k}", f"I{k}") for k in range(4)])
    store.record_comparison(["i0", "i1"], winner="i0")
    store.add_items([Item("i0", "I0", {"set_aside": True})])
    found = Study("test", tmp_path)
    assert found.usable == {"i1", "i2", "i3"}
    assert found.answers == 1
    asker = Asker(
        found.items, found.families, random.Random(1), usable=found.usable, across=True
    )
    assert all("i0" not in pair for pair in asker._pairs(50))


def test_settings_a_domain_does_not_know_are_left_alone(tmp_path):
    (tmp_path / "domain.json").write_text('{"question": "Which?", "later": 1}')
    assert study.settings.load(tmp_path).question == "Which?"
    assert study.settings.load(tmp_path / "none").cover == 0


__all__ = ["World"]
