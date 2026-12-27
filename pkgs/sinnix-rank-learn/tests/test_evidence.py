"""What survives when only the recorded answers are left. All simulated."""

from __future__ import annotations

import itertools
import json
import shutil

import numpy as np
import pytest
from rank_core import Item, Store, portable
from rank_core.store import read_records
from sinnix_rank_learn import represent, words
from sinnix_rank_learn.observed import export
from sinnix_rank_learn.study import Study


def raw(store):
    return list(read_records(store.comparisons_path))


def test_a_report_is_the_same_after_restoring_the_raw_export(world, tmp_path):
    w = world(families=30, taste="number")
    study = w.sitting(45, arm="random")
    study.store.undo(study.data[3].id)
    shutil.rmtree(w.dir / "derived")
    before = Study("test", w.dir)
    text = "\n".join(json.dumps(r) for r in portable.lines(before.store))
    restored = Store(tmp_path / "restored")
    portable.merge(restored, [json.loads(line) for line in text.splitlines()])
    after = Study("test", restored.domain_dir)
    assert after.data == before.data and len(after.data) == 44
    reports = [s.report() for s in (before, after)]
    for report in reports:
        assert report.pop("made_at")
    assert reports[0] == reports[1]
    assert reports[0]["computed"]["properties"]


def test_the_answers_alone_give_the_same_observed_facts(world, tmp_path):
    w = world(families=30)
    before = w.sitting(40, arm="random")
    restored = Store(tmp_path / "restored")
    portable.merge(restored, raw(before.store))
    after = Study("test", restored.domain_dir)
    assert after.data == before.data
    assert after.observed() == before.observed()
    assert export("d", restored.load_items(), raw(restored)) == export(
        "d", before.items, raw(before.store)
    )


def test_an_old_answer_cites_what_was_shown_and_no_invented_question(tmp_path):
    store = Store(tmp_path)
    store.add_items([Item("a", "First text"), Item("b", "B", {"refs": ["note:7@3"]})])
    store.record_comparison(["a", "b"], "a", said="calmer")
    (then,) = export("d", store.load_items(), raw(store))
    store.add_items([Item("a", "Second text")])
    asked = {"question": "Which is calmer?", "criterion_ref": "calm@1"}
    store.record_comparison(["a", "b"], None, kind="neither", provenance=asked)
    first, second = export("d", store.load_items(), raw(store))
    assert first == then
    assert first["question"] is None and first["said"] == "calmer"
    assert first["refs"] == [None, ["note:7@3"]]
    assert first["shown"][0] != second["shown"][0]
    assert second["answer"] == "neither" and second["criterion_ref"] == "calm@1"

    study = Study("d", tmp_path)
    assert study.answers == 1, "wanting neither is not a tie"
    said = " ".join(x["text"] for x in words._observed(study.observed()))
    assert "1 time you wanted neither" in said
    assert "1 answer is about an item whose content has changed" in said


def test_an_answer_that_cannot_say_what_was_shown_says_so(tmp_path):
    old = {"at": "2026-01-01T00:00:00Z", "kind": "pair", "winner": "a"}
    store = Store(tmp_path / "old")
    store.add_items([Item("a", "A"), Item("b", "B")])
    rows = [old | {"id": "1", "set": ["a", "b"]}, old | {"id": "2", "set": ["a", "x"]}]
    store.comparisons_path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    store.record_comparison(["a", "b"], "a")
    known, unknown, new = export("d", store.load_items(), raw(store))
    assert known["described"] == "later" and None not in known["shown"]
    assert unknown["shown"][1] is None, "an id is not content"
    assert "described" not in new
    restored = Store(tmp_path / "restored")
    portable.merge(restored, portable.lines(store))
    assert export("d", restored.load_items(), raw(restored)) == [known, unknown, new]


@pytest.mark.parametrize("kind", ["neither", "remark", "unknown", "skip"])
def test_a_report_follows_every_kind_of_answer_it_counts(world, kind):
    w = world(families=20)
    study = w.sitting(5, arm="random")
    report = study.report()
    a, b = study.ids[:2]
    told = {"unknown": [a]} if kind == "unknown" else {}
    one = study.store.record_comparison(
        [a, b], None, kind=kind, said="so be it", provenance=told
    )
    study.reload()
    assert study.standing(report)["state"] == "behind"
    later = study.report()
    assert later["run"] != report["run"]
    assert study.standing(later)["state"] == "current"
    study.store.undo(one)
    study.reload()
    assert study.standing(later)["state"] == "stale"


def test_a_remark_does_not_mean_the_item_is_known_after_all(tmp_path):
    store = Store(tmp_path)
    store.add_items([Item(i, i) for i in "ab"])
    store.record_comparison(["a", "b"], None, "unknown", provenance={"unknown": ["a"]})
    store.record_comparison(["a", "b"], None, "remark", said="who made this?")
    assert Study("d", tmp_path).not_known == {"a"}


def test_answers_to_different_questions_are_not_mixed_in_silence(tmp_path):
    store = Store(tmp_path)
    store.add_items([Item(i, i) for i in "ab"])
    for q in ("Which is calmer?", "Which is braver?"):
        store.record_comparison(["a", "b"], "a", provenance={"question": q})
    said = " ".join(x["text"] for x in words._observed(Study("d", tmp_path).observed()))
    assert (
        '2 different wordings of the question and are read as one: "Which is b' in said
    )


def test_a_few_answers_about_variants_teach_about_their_levels(tmp_path):
    """Eight made-up variants in three dimensions; density decides."""
    levels = {
        "density": ("low", "high"),
        "view": ("time", "themes"),
        "tone": ("a", "b"),
    }
    items = [
        Item("-".join(v), " ".join(v), {"features": dict(zip(levels, v, strict=True))})
        for v in itertools.product(*levels.values())
    ]
    store = Store(tmp_path)
    store.add_items(items)
    (tmp_path / "domain.json").write_text('{"across": true}')
    names, table = represent.feature_table(store.load_items(), {})
    assert names[:2] == ["density = high", "density = low"] and len(names) == 6
    rng = np.random.default_rng(1)
    ids = [i.id for i in items]
    for _ in range(12):
        a, b = map(str, rng.choice(ids, 2, replace=False))
        high = [i.startswith("high") for i in (a, b)]
        winner = None if high[0] == high[1] else (a if high[0] else b)
        store.record_comparison([a, b], winner)
    study = Study("d", tmp_path)
    worth = dict(zip(study.ids, study.fit().mean, strict=True))
    # Whatever else they are, every dense variant is above every sparse one.
    dense = [w for i, w in worth.items() if i.startswith("high")]
    assert min(dense) > max(w for i, w in worth.items() if i.startswith("low"))
    assert study.report()["computed"]["status"] == "too few choices"
