"""Asking, hypotheses, staleness and a domain that is not pictures."""

from __future__ import annotations

import copy
import json
import random
from collections import Counter

import numpy as np
import pytest
from rank_core import Item, Store
from sinnix_rank_learn import hypotheses, words
from sinnix_rank_learn.ask import REPEAT_GAP, Asker
from sinnix_rank_learn.evaluate import block_of
from sinnix_rank_learn.observed import export
from sinnix_rank_learn.study import Study


def test_a_sitting_mixes_reasons_and_sides(world):
    study = world().sitting(120)
    arms = Counter(c.arm for c in study.data)
    assert set(arms) == {"random", "learn", "discover", "repeat"}
    for position, choice in enumerate(study.data):
        if choice.repeat_of:
            first = next(c for c in study.data if c.id == choice.repeat_of)
            assert (choice.left, choice.right) == (first.right, first.left)
            assert position - study.data.index(first) > REPEAT_GAP
        elif choice.arm in ("random", "learn"):
            left, right = study.families[choice.left], study.families[choice.right]
            assert left != right and block_of(left) == block_of(right)
    pairs = Counter(c.pair for c in study.data if not c.repeat_of)
    assert max(pairs.values()) == 1


def test_learning_questions_teach_faster_than_random_ones(world):
    def error(arm):
        found = []
        for seed in range(3):
            w = world(f"{arm}{seed}", seed=seed)
            fit = w.sitting(45, arm=arm, seed=seed).fit()
            found.append(np.corrcoef(fit.mean, w.worth)[0, 1])
        return np.mean(found)

    assert error("learn") > error("random")


def test_a_hypothesis_is_tested_only_on_later_probes(world):
    w = world(strength=6.0)
    study = w.sitting(80, arm="random")
    row = hypotheses.state(study.dir, "fog", 1, study.data, "test", planned=10)
    before = study.tests()[0]
    assert (before["answers"], before["status"]) == (0, "being tested")

    study = w.sitting(6, arm="probe", seed=5)
    level = study.level("fog")
    probes = [c for c in study.data if c.hypothesis == row["id"]]
    assert len(probes) == 6
    assert all(
        abs(level[study.index[c.left]] - level[study.index[c.right]]) >= 1.5
        for c in probes
    )
    halfway = study.tests()[0]
    assert halfway["status"] == "being tested" and "chance_true" not in halfway

    study = w.sitting(8, arm="probe", seed=6)
    done = study.tests()[0]
    assert done["answers"] == 10 and done["status"] == "held up"
    report = study.report()
    study.save(report)
    assert study.runs()[-1]["hypotheses"][0]["for"] == done["for"]
    assert "held up" in str(words.findings(report)[-1])
    assert not study.probes(study.fit()), "no more questions once the plan is used up"


def test_choices_a_hypothesis_came_from_cannot_support_it(world):
    study = world().sitting(40, arm="random")
    row = hypotheses.state(study.dir, "fog", 1, study.data, "test", planned=5)
    # The same choices relabelled as probes, as a careless reader might.
    from dataclasses import replace

    posing = [replace(c, hypothesis=row["id"]) for c in study.data]
    found = hypotheses.test(
        hypotheses.load(study.dir)[0], study.level("fog"), study.index, posing
    )
    assert found["answers"] == 0


def test_an_untrue_hypothesis_does_not_hold_up(world):
    w = world(taste="none")
    study = w.sitting(30, arm="random")
    hypotheses.state(study.dir, "neon", 1, study.data, "test", planned=14)
    study = w.sitting(14, arm="probe", seed=2)
    assert study.tests()[0]["status"] in ("undecided", "contradicted")


def test_a_report_names_every_record_and_item_it_speaks_of(world):
    w = world(strength=6.0)
    study = w.sitting(60, arm="random")
    a, b = study.ids[:2]
    skip = study.store.record_comparison([a, b], None, kind="skip")
    hypotheses.state(study.dir, "fog", 1, study.data, "test")
    study = w.sitting(4, arm="probe", seed=3)
    report = study.report()
    raw = [json.loads(x) for x in study.store.comparisons_path.read_text().splitlines()]
    records = export("test", study.items, raw, "Which?")
    assert [r["n"] for r in records] == list(range(1, len(raw) + 1))
    shown = {name for r in records for name in r["shown"]}
    cases = [
        case
        for row in report["computed"]["properties"]
        for case in row["counted"]["examples"]
    ] + report["computed"]["missed"]["surprises"]
    assert cases and {c[k] for c in cases for k in ("picked", "over")} <= shown
    (tested,) = report["hypotheses"]
    assert len(tested["made_from"]) == 60 and len(tested["tested_on"]) == 4
    assert not set(tested["made_from"]) & set(tested["tested_on"])
    assert report["inputs"]["skips"]["ids"] == [skip]

    assert study.standing(report)["state"] == "current"
    study.store.undo(skip)
    study.reload()
    assert study.standing(report)["state"] == "stale"


def test_undoing_a_choice_makes_a_report_stale_and_restoring_it_does_not(world):
    study = world().sitting(35, arm="random")
    report = study.report()
    study.save(report)
    assert study.standing(report)["stale"] is False
    undo = study.store.undo(study.data[3].id)
    study.reload()
    assert (
        study.standing(report)["stale"]
        and study.standing(report)["undone_choices_used"] == 1
    )
    second = study.report()
    study.save(second)
    assert second["run"] != report["run"] and len(study.runs()) == 2
    study.store.undo(undo)
    study.reload()
    assert study.standing(report)["stale"] is False
    assert study.standing(second)["state"] == "behind", "a restored answer is news"


def test_proposals_are_few_new_and_name_their_inputs(world):
    study = world(strength=6.0).sitting(150, arm="random")
    report = study.report()
    made = study.propose(report)
    assert 1 <= len(made) <= hypotheses.MOST_OPEN
    assert made[0]["property"] == "fog" and made[0]["direction"] == 1
    assert len(made[0]["made_from"]) == 150
    again = study.propose(report)
    assert not {(h["property"], h["direction"]) for h in again} & {
        (h["property"], h["direction"]) for h in made
    }


def test_a_property_that_could_be_luck_is_not_claimed(world):
    study = world(strength=6.0).sitting(150, arm="random")
    report = study.report()
    first = report["computed"]["properties"][0]
    assert first["property"] == "fog" and first["clear"]
    weak = first | {"property": "neon", "clear": False, "suggestive": False}
    report["computed"]["properties"] = [first, weak]
    texts = [
        line["text"] for section in words.findings(report) for line in section["lines"]
    ]
    assert sum("times when two items clearly differed" in text for text in texts) == 1
    assert any("“neon”. So far that could be luck." in text for text in texts)
    (made,) = study.propose(report)
    assert made["property"] == "fog"


def test_recommendations_say_whether_they_are_personal(world):
    w = world(strength=6.0)
    empty = Study("test", w.dir)
    first = empty.discover(empty.fit())
    assert first["personal"] is False and first["groups"]["likely"] == []
    assert len(first["groups"]["different"]) >= 4

    study = w.sitting(120)
    found = study.discover(study.fit(), 12)
    assert found["personal"] is True
    seen = {i for c in study.data for i in (c.left, c.right)}
    liked = [c["id"] for c in found["groups"].pop("favourites")]
    assert len(liked) == 4 and set(liked) <= seen
    assert np.mean([w.worth[study.index[i]] for i in liked]) > np.mean(w.worth)
    cards = [c for group in found["groups"].values() for c in group]
    assert len({c["id"] for c in cards}) == len(cards) == 12
    assert all(
        c["id"] not in seen and study.items[c["id"]].meta["pool"] == "discovery"
        for c in cards
    )
    likely = [w.worth[study.index[c["id"]]] for c in found["groups"]["likely"]]
    assert np.mean(likely) > np.mean(w.worth) + 0.5 * np.std(w.worth)


def test_a_text_domain_with_labels_and_no_vectors_works(tmp_path):
    rng = random.Random(0)
    store = Store(tmp_path)
    store.add_items(
        [
            Item(
                f"tea-{k}",
                f"Tea {k}",
                {"kind": ("green", "black", "herbal")[k % 3], "strength": k % 5},
            )
            for k in range(60)
        ]
    )
    study = Study("tea", tmp_path)
    asker = Asker(study.items, study.families, rng)
    for _ in range(150):
        asker.update(
            study.fit({"features": 3.0, "this item alone": 0.3}),
            study.data,
            study.asked(),
        )
        question = asker.next()
        a, b = question["set"]
        green = [study.items[i].meta["kind"] == "green" for i in (a, b)]
        winner = (
            a
            if green[0] > green[1]
            else b
            if green[1] > green[0]
            else rng.choice([a, b])
        )
        store.record_comparison(
            [a, b], winner=winner, provenance={"arm": question["arm"]}
        )
        study.reload()
    computed = study.computed()
    assert computed["models"]["features"]["verdict"] == "predicts unseen families"
    assert computed["properties"][0]["property"] == "kind = green"


def test_a_small_domain_still_gets_questions(tmp_path):
    store = Store(tmp_path)
    store.add_items([Item(name, name) for name in ("one", "two", "three")])
    study = Study("small", tmp_path)
    asker = Asker(study.items, study.families, random.Random(1))
    for _ in range(6):
        asker.update(study.fit(), study.data, study.asked())
        question = asker.next()
        assert len(set(question["set"])) == 2
        store.record_comparison(
            question["set"],
            winner=question["set"][0],
            provenance={"arm": question["arm"]},
        )
        study.reload()


def test_exported_choices_name_content_not_paths(tmp_path):
    store = Store(tmp_path)
    store.add_items(
        [
            Item("a", "A", {"image": "/private/a.jpg", "sha256": "1" * 64}),
            Item("b", "B", {"image": "/private/b.jpg", "sha256": "2" * 64}),
        ]
    )
    judged = store.record_comparison(
        ["b", "a"], winner="a", provenance={"arm": "random", "session": "s"}
    )
    store.record_comparison(["a", "b"], winner=None, kind="skip")
    store.record_comparison(["a", "b"], winner=None)
    store.undo(judged)
    raw = [
        __import__("json").loads(x)
        for x in store.comparisons_path.read_text().splitlines()
    ]
    rows = export("pictures", store.load_items(), raw, "Which would you rather have?")
    assert [r.get("answer") for r in rows] == ["right", "skip", "tie", None]
    assert rows[0]["shown"] == ["sha256:" + "2" * 64, "sha256:" + "1" * 64]
    assert rows[3] == {
        "v": 1,
        "n": 4,
        "kind": "observed",
        "type": "undo",
        "id": rows[3]["id"],
        "at": rows[3]["at"],
        "undoes": judged,
    }
    assert "/private" not in str(rows)


def test_an_unknown_vector_format_is_refused(world):
    w = world()
    recipe = next((w.dir / "derived/vectors").glob("*/recipe.json"))
    recipe.write_text(recipe.read_text().replace('"v": 1', '"v": 2'))
    with pytest.raises(ValueError, match="unknown vector format"):
        _ = Study("test", w.dir).vectors


def test_a_copy_of_a_study_keeps_the_answers_it_was_taken_with(world):
    """The page weighs a copy while new answers arrive."""
    w = world(families=20)
    study = w.sitting(6, arm="random")
    taken = copy.copy(study)
    before = [c.id for c in taken.data], len(taken.comparisons)
    a, b = study.ids[:2]
    study.store.record_comparison([a, b], winner=a, provenance={"arm": "random"})
    study.reload()
    assert len(study.data) == len(before[0]) + 1
    assert ([c.id for c in taken.data], len(taken.comparisons)) == before
