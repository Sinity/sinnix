"""Answers that stand alone, and a domain restored from them."""

from __future__ import annotations

import json

import pytest
from rank_core import portable, readings
from rank_core.store import Item, Store, cite, read_log, read_records


def rows_of(store):
    return list(read_records(store.comparisons_path))


@pytest.fixture
def judged(tmp_path):
    """Every kind of outcome, a revised item, an undo and an undone undo."""
    store = Store(tmp_path / "first")
    store.add_items(
        [
            Item("a", "Timeline", {"features": {"density": "high"}, "refs": ["x:1@2"]}),
            Item("b", "Themes", {"sha256": "b" * 64}),
            Item("c", "Split view", {"features": {"density": "low"}}),
        ]
    )
    asked = {"question": "Which shows the reasons better?", "criterion_ref": "why@2"}
    store.record_comparison(
        ["b", "a"],
        "a",
        provenance=asked | {"presentation": {"width": 1280}, "shown_with": ["s:9@1"]},
        said="less scrolling",
    )
    tie = store.record_comparison(["a", "c"], None)
    neither = store.record_comparison(["b", "c"], None, kind="neither")
    store.record_comparison(["a", "b"], None, kind="skip")
    store.record_comparison(["a", "b", "c"], "c", kind="choice-set")
    store.record_comparison([], None, kind="remark", said="show me the evidence first")
    store.undo(tie)
    store.undo(store.undo(neither))
    store.add_items([Item("a", "Timeline, wider", {"features": {"density": "low"}})])
    store.record_comparison(["a", "b"], "b")
    return store


def test_an_answer_says_what_was_shown_even_after_the_item_changed(judged):
    first, *_, last = rows_of(judged)
    assert [s["label"] for s in first["shown"]] == ["Themes", "Timeline"]
    assert first["shown"][0]["content"] == "sha256:" + "b" * 64
    assert first["shown"][1]["meta"]["refs"] == ["x:1@2"]
    assert last["shown"][0]["label"] == "Timeline, wider"
    assert last["shown"][0]["content"] != first["shown"][1]["content"]
    assert first["said"] == "less scrolling"
    # No question was recorded, and none is made up.
    assert "provenance" not in last


def test_the_answer_log_alone_restores_the_domain(judged, tmp_path):
    copy = [json.loads(x) for x in judged.comparisons_path.read_text().splitlines()]
    restored = Store(tmp_path / "second")
    done = portable.merge(restored, copy)
    assert done["answers"] == 7 and done["undos"] == 3 and done["items"] == 3
    assert rows_of(restored) == rows_of(judged)
    assert read_log(restored.comparisons_path).live == (
        read_log(judged.comparisons_path).live
    )
    assert restored.load_items() == judged.load_items()
    # Both versions of the changed item are registered, in their order.
    names = [r["label"] for r in read_records(restored.items_path) if r["id"] == "a"]
    assert names == ["Timeline", "Timeline, wider"]


def test_a_second_import_adds_nothing(judged, tmp_path):
    restored = Store(tmp_path / "second")
    everything = list(portable.lines(judged))
    portable.merge(restored, everything)
    before = {p.name: p.read_bytes() for p in restored.domain_dir.iterdir()}
    done = portable.merge(restored, everything)
    assert done["already_there"] == 10
    assert not any(v for k, v in done.items() if k in ("answers", "undos", "items"))
    assert {p.name: p.read_bytes() for p in restored.domain_dir.iterdir()} == before


def test_the_raw_export_also_has_what_was_never_shown(judged, tmp_path):
    judged.add_items([Item("d", "Never shown")])
    (judged.domain_dir / "domain.json").write_text('{"question": "Which?"}')
    read = readings.add(
        judged, [rows_of(judged)[0]["id"]], "a model", "wants less text"
    )
    restored = Store(tmp_path / "second")
    portable.merge(restored, json.loads(json.dumps(list(portable.lines(judged)))))
    assert restored.load_items() == judged.load_items()
    assert list(restored.load_items()) == list(judged.load_items())
    assert json.loads((restored.domain_dir / "domain.json").read_text())
    assert [r["id"] for r in readings.current(restored)] == [read]
    assert list(portable.lines(restored)) == list(portable.lines(judged))


def test_an_import_into_a_domain_in_use_changes_nothing_that_was_there(
    judged, tmp_path
):
    other = Store(tmp_path / "other")
    other.add_items(
        [Item("a", "Another text"), Item("b", "Themes", {"sha256": "b" * 64})]
    )
    mine = other.record_comparison(["a", "b"], "b")
    done = portable.merge(other, rows_of(judged))
    assert other.load_items()["a"].label == "Another text"
    assert done["items_registered_with_other_content"] == 1
    assert rows_of(other)[0]["id"] == mine and len(rows_of(other)) == 11


def test_an_answer_from_elsewhere_brings_its_items_and_keeps_unknown_fields(tmp_path):
    store = Store(tmp_path)
    row = {
        "id": "one",
        "at": "2026-01-01T00:00:00Z",
        "kind": "pair",
        "set": ["v1", "v2"],
        "winner": "v2",
        "shown": [
            {"id": "v1", "label": "One", "content": "sha256:" + "1" * 64, "meta": {}},
            {"id": "v2", "label": "Two", "content": "sha256:" + "2" * 64},
        ],
        "sinex": "event:123",
    }
    portable.merge(store, [row])
    assert cite(store.load_items()["v2"]) == "sha256:" + "2" * 64
    assert rows_of(store) == [row]
    assert store.load_comparisons()[0].winner == "v2"


GOOD = {"id": "x", "at": "2026-01-01T00:00:00Z", "kind": "pair", "set": ["a", "b"]}


@pytest.mark.parametrize(
    "change, why",
    [
        ({"id": None}, "no id"),
        ({"at": "yesterday"}, "UTC"),
        ({"at": "2026-01-01T00:00:00+01:00"}, "UTC"),
        ({"kind": "vote"}, "unknown kind"),
        ({"set": ["a", "a"]}, "against itself"),
        ({"set": ["a"]}, "fewer than two"),
        ({"winner": "c"}, "not shown"),
        ({"kind": "neither", "winner": "a"}, "cannot have a winner"),
        ({"kind": "remark"}, "without words"),
        ({"shown": [{"id": "b"}, {"id": "a"}]}, "another order"),
        ({"shown": [{"id": "a", "content": "v3"}, {"id": "b"}]}, "sha256"),
        ({"log": "../escape", "row": {}}, "unknown log"),
        ({"settings": "../escape", "value": 1}, "unknown settings"),
    ],
)
def test_one_bad_line_stops_the_whole_import(tmp_path, change, why):
    store = Store(tmp_path / "new")
    with pytest.raises(ValueError, match=f"line 2: .*{why}"):
        portable.merge(store, [GOOD | {"id": "fine"}, GOOD | change])
    assert not store.domain_dir.exists()


def test_one_id_cannot_stand_for_two_answers(tmp_path):
    store = Store(tmp_path)
    portable.merge(store, [GOOD | {"winner": "a"}])
    with pytest.raises(ValueError, match="another answer"):
        portable.merge(store, [GOOD | {"winner": "b"}])
    assert len(rows_of(store)) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"provenance": {"question": "Another question?"}},
        {
            "shown": [
                {"id": "a", "label": "A", "content": "sha256:" + "9" * 64},
                {"id": "b", "label": "B"},
            ]
        },
    ],
)
def test_the_same_pick_about_something_else_is_another_answer(tmp_path, change):
    store = Store(tmp_path)
    store.add_items([Item("a", "A"), Item("b", "B")])
    one = store.record_comparison(["a", "b"], "a", provenance={"question": "Which?"})
    (row,) = rows_of(store)
    assert portable.merge(store, [row])["already_there"] == 1
    with pytest.raises(ValueError, match=f"{one} is recorded with another answer"):
        portable.merge(store, [row | change])


def test_an_old_answer_without_its_items_is_kept_and_reported(tmp_path):
    store = Store(tmp_path / "old")
    store.add_items([Item("a", "A"), Item("b", "B")])
    store.comparisons_path.write_text(json.dumps(GOOD | {"winner": "a"}) + "\n")
    alone = Store(tmp_path / "alone")
    done = portable.merge(alone, rows_of(store))
    assert done["answers"] == done["answers_about_unknown_items"] == 1
    full = Store(tmp_path / "full")
    done = portable.merge(full, portable.lines(store))
    assert done["answers"] == 1 and done["answers_about_unknown_items"] == 0
    # The original and its later description are the same answer.
    assert portable.merge(store, portable.lines(full))["already_there"] == 1


def test_an_undo_of_nothing_known_is_reported(tmp_path):
    undo = {"id": "u", "at": GOOD["at"], "delete": "elsewhere"}
    done = portable.merge(Store(tmp_path), [undo])
    assert done["undos"] == done["undos_of_unknown_answers"] == 1


def test_an_old_answer_is_described_as_the_items_are_now(tmp_path):
    store = Store(tmp_path / "old")
    store.add_items([Item("a", "A")])
    store.comparisons_path.write_text(json.dumps(GOOD) + "\n")
    row = [r for r in portable.lines(store) if "set" in r][0]
    assert row["shown"][0]["label"] == "A" and row["shown"][0]["described"] == "later"
    assert row["shown"][1] == {"id": "b"}
    assert rows_of(store) == [GOOD], "the log itself is never rewritten"


def test_a_reading_is_apart_from_the_answers_and_can_be_replaced(judged):
    answer = rows_of(judged)[0]["id"]
    log = judged.comparisons_path.read_bytes()
    first = readings.add(
        judged, [answer], "model one", "wants density", topic="density"
    )
    second = readings.add(
        judged, [answer], "model two", "wants reasons", replaces=first
    )
    (held,) = readings.current(judged)
    assert held["id"] == second and held["rests_on_undone"] == []
    judged.undo(answer)
    assert readings.current(judged)[0]["rests_on_undone"] == [answer]
    readings.withdraw(judged, second)
    assert [r["id"] for r in readings.current(judged)] == [first]
    assert judged.comparisons_path.read_bytes().startswith(log)
    with pytest.raises(ValueError, match="no such answer"):
        readings.add(judged, ["nothing"], "a model", "guess")
