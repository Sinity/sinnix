import json
import random
import re

from rank_core.store import Item, Store, append_log, read_log


def test_store_round_trips_items_and_comparisons(tmp_path):
    store = Store(tmp_path / "domain")
    store.add_items([Item(id="a", label="Alpha"), Item(id="b", label="Beta")])
    cid = store.record_comparison(["a", "b"], winner="a", context="test")

    items = store.load_items()
    assert set(items) == {"a", "b"}
    assert items["a"].label == "Alpha"

    comparisons = store.load_comparisons()
    assert len(comparisons) == 1
    assert comparisons[0].id == cid
    assert comparisons[0].winner == "a"
    assert comparisons[0].context == "test"


def test_store_undo_tombstones_without_deleting_the_raw_line(tmp_path):
    store = Store(tmp_path / "domain")
    cid = store.record_comparison(["a", "b"], winner="a")
    store.undo(cid)

    assert store.load_comparisons() == []  # tombstoned: not in the live view
    raw_lines = store.comparisons_path.read_text().splitlines()
    assert (
        len(raw_lines) == 2
    )  # append-only: original record + delete marker survive on disk


def test_store_rejects_unknown_kind(tmp_path):
    import pytest

    store = Store(tmp_path / "domain")
    with pytest.raises(ValueError):
        store.record_comparison(["a", "b"], winner="a", kind="bogus")


def test_append_log_stamps_records_with_the_shared_utc_helper(tmp_path, monkeypatch):
    """The judgment log's ``at`` comes from ``sinnix_lib.ledger.utc_ts``.

    Comparisons are joined against ledgers other producers write, so the stamp
    is the estate's helper rather than a local copy that happens to agree
    today. A re-introduced local definition never sees the sentinel.
    """
    import rank_core.store as store_module

    monkeypatch.setattr(store_module, "utc_ts", lambda: "SENTINEL-UTC-TS")
    path = tmp_path / "log.jsonl"
    store_module.append_log(path, {"kind": "pair"})

    record = json.loads(path.read_text().splitlines()[0])
    assert record["at"] == "SENTINEL-UTC-TS"


def test_append_log_emits_second_precision_utc(tmp_path):
    path = tmp_path / "log.jsonl"
    append_log(path, {"kind": "pair"})

    record = json.loads(path.read_text().splitlines()[0])
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", record["at"])


def test_store_uses_durable_shared_append_for_items_and_comparisons(
    tmp_path, monkeypatch
):
    import rank_core.store as store_module

    calls = []
    original = store_module.append_jsonl

    def record_append(path, record, **kwargs):
        calls.append((path, record, kwargs))
        original(path, record, **kwargs)

    monkeypatch.setattr(store_module, "append_jsonl", record_append)
    store = store_module.Store(tmp_path / "domain")
    store.add_items([store_module.Item(id="a", label="Alpha")])
    store.record_comparison(["a"], winner="a")

    assert [call[1]["id"] for call in calls[:1]] == ["a"]
    assert calls[1][1]["kind"] == "pair"
    assert all(call[2] == {"fsync": True} for call in calls)


def test_undoing_an_undo_restores_the_judgment(tmp_path):
    store = Store(tmp_path)
    judgment = store.record_comparison(["a", "b"], winner="a")
    undo = store.undo(judgment)
    assert store.load_comparisons() == []
    redo = store.undo(undo)
    assert [c.id for c in store.load_comparisons()] == [judgment]
    store.undo(redo)
    assert store.load_comparisons() == []


def test_a_retry_appended_after_its_undo_stays_undone(tmp_path):
    path = tmp_path / "comparisons.jsonl"
    record = {"kind": "pair", "id": "retry", "set": ["a", "b"], "winner": "a"}
    append_log(path, dict(record))
    append_log(path, {"delete": "retry"})
    append_log(path, dict(record))
    replay = read_log(path)
    assert replay.live == []
    assert replay.tombstoned == {"retry"}


def test_provenance_round_trips_and_is_absent_when_unknown(tmp_path):
    store = Store(tmp_path)
    store.record_comparison(["a", "b"], winner="a", provenance={"arm": "random"})
    store.record_comparison(["a", "c"], winner="c")
    first, second = store.load_comparisons()
    assert first.provenance == {"arm": "random"}
    assert first.to_dict()["provenance"] == {"arm": "random"}
    assert "provenance" not in second.to_dict()


def test_the_order_of_lines_does_not_decide_what_is_undone(tmp_path):
    """Chains and branches of undos, merged from files in any order."""
    rows = [{"id": i, "kind": "pair", "set": ["a", "b"]} for i in ("p", "q", "r")]
    rows += [
        {"id": "u1", "delete": "p"},
        {"id": "u2", "delete": "u1"},
        {"id": "u3", "delete": "u2"},
        # Undone twice, and only one of the two taken back.
        {"id": "v1", "delete": "q"},
        {"id": "v2", "delete": "q"},
        {"id": "v3", "delete": "v1"},
        {"id": "w1", "delete": "r"},
        {"id": "w2", "delete": "w1"},
    ]
    for seed in range(60):
        random.Random(seed).shuffle(rows)
        path = tmp_path / f"{seed}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        assert read_log(path).tombstoned == {"p", "q"}
    # Undos in a circle undo nothing, and do not hang.
    path.write_text('{"id": "x", "delete": "y"}\n{"id": "y", "delete": "x"}\n')
    assert read_log(path).tombstoned == set()
