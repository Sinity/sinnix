"""Whether a taste carries between domains. Every answer here is simulated."""

from __future__ import annotations

import json

import numpy as np
import pytest
from conftest import CONCEPTS, DIMS, World
from rank_core import Item
from sinnix_rank_learn import cli, transfer, words
from sinnix_rank_learn.study import Study
from sinnix_rank_learn.transfer import Joint, blocks_of, carries, side

MODEL = "qwen-test@01234567"


@pytest.fixture()
def two(tmp_path):
    """Two domains in one space whose tastes correlate by `alike`."""

    def make(alike=1.0, answers=(120, 50), families=40, seed=1):
        space = np.linalg.qr(np.random.default_rng(seed).normal(size=(DIMS, DIMS)))[0]
        first = World(tmp_path / "a", seed=seed, families=families, directions=space)
        second = World(
            tmp_path / "b",
            seed=seed + 50,
            families=families,
            directions=space,
            apart=2.0,
        )
        way = alike * space[0] + np.sqrt(1 - alike**2) * space[1]
        second.worth = second.latent @ way * second.strength
        for w, n in zip((first, second), answers, strict=True):
            if n:
                w.sitting(n, "random", seed)
        return first, second

    return make


def sides(*worlds, part=""):
    return [side(Study(w.dir.name, w.dir), part, MODEL) for w in worlds]


def test_slow_the_same_taste_carries_over(two):
    result = carries(sides(*two(1.0)), curve=False)
    models = result["models"]
    assert models["together"]["bits_saved"] > models["alone"]["bits_saved"] + 0.03
    assert models["source_only"]["bits_saved"] > 0.2
    assert result["alike"]["interval"][0] > 0
    assert result["reading"] in ("helps", "not separated")


def test_help_needs_more_than_a_gain():
    def row(*readings, naive="not separated"):
        names = ("alone", "vectors_dealt_at_random", "answers_flipped_at_random")
        return {
            "together_against": {
                n: {"reading": r} for n, r in zip(names, readings, strict=True)
            },
            "one_taste_against_alone": {"reading": naive},
        }

    better, worse, unclear = "first is better", "second is better", "not separated"
    assert transfer.reading(row(better, better, better)) == "helps"
    shuffled = "no better than a shuffled source"
    assert transfer.reading(row(better, unclear, better)) == shuffled
    assert transfer.reading(row(better, better, unclear)) == shuffled
    assert transfer.reading(row(worse, better, better)) == "hurts"
    assert transfer.reading(row(unclear, better, better)) == unclear
    naive = row(unclear, unclear, unclear, naive=worse)
    assert transfer.reading(naive) == "different taste"


def test_slow_an_opposite_taste_is_told_apart_and_misleads_a_naive_model(two):
    result = carries(sides(*two(-1.0)), curve=False)
    assert result["alike"]["interval"][1] < 0
    assert result["models"]["source_only"]["bits_saved"] < 0
    assert result["one_taste_against_alone"]["reading"] == "second is better"


def test_slow_an_unrelated_taste_is_not_said_to_help(two):
    result = carries(sides(*two(0.0)), curve=True)
    assert result["reading"] not in ("helps", "no better than a shuffled source")
    low, high = result["alike"]["interval"]
    assert low < 0 < high
    points = result["learning_curve"]
    assert [p["trained_on"] for p in points] == [5, 10, 20]
    assert {"alone", "together"} <= set(points[0])


def test_too_few_answers_give_counts_and_no_claim(two):
    first, second = two(answers=(10, 0), families=10)
    result = carries(sides(first, second))
    assert result["status"] == "too little to say"
    assert "models" not in result and "alike" not in result
    said = " ".join(result["missing"])
    assert "a: 10 of 30 answers" in said and "b: 0 of 30 answers" in said
    assert "b: 10 of 25 separate groups" in said
    assert "0 of 30 answers to random questions" in said


def test_what_is_held_out_is_held_out_in_every_domain(two, monkeypatch):
    first, second = two(answers=(60, 40), families=40)
    # The same makers in both, three families each, and one shared family.
    for w in (first, second):
        items = w.store.load_items()
        w.store.add_items(
            [
                Item(i, item.label, item.meta | {"creator": f"m{k // 3 % 30}"})
                for k, (i, item) in enumerate(items.items())
            ]
        )
        settings = {"hold_out": ["family", "creator"], "near_copies": False}
        (w.dir / "domain.json").write_text(json.dumps(settings))
    both = sides(first, second)
    seen = []
    real = Joint.predict

    def watch(self, use, test, *args, **kwargs):
        seen.append((self, use, test))
        return real(self, use, test, *args, **kwargs)

    monkeypatch.setattr(Joint, "predict", watch)
    assert carries(both, curve=False)["status"] == "evaluated"

    def makers(joint, rows):
        found = set()
        for k in np.flatnonzero(rows):
            for end in (joint.data[k].left, joint.data[k].right):
                n, _, item = end.partition(":")
                meta = both[int(n)].study.items[item].meta
                found |= {meta["creator"], meta["family"]}
        return found

    checked = [(j, use, test) for j, use, test in seen if not (use & test).any()]
    assert len(checked) >= 20
    for joint, use, test in checked:
        assert not makers(joint, use) & makers(joint, test)


def test_tested_questions_stay_within_the_blocks_they_were_asked_in(two):
    both = sides(*two(answers=(40, 60)))
    blocks, counts = blocks_of(both)
    joint = Joint(both, blocks)
    mine = joint.of == 1
    assert (joint.held[mine, 0] == joint.held[mine, 1]).mean() > 0.95
    assert counts[1] == 40


def test_more_than_two_domains_have_a_valid_prior():
    for n in range(2, 7):
        values = transfer.possible(n)
        assert 0 in values and values[-1] == 1 and len(values) >= 5
        for value in values:
            table = np.where(np.eye(n, dtype=bool), 1.0, value)
            assert np.linalg.eigvalsh(table).min() > -1e-9


def test_items_without_the_input_are_left_out_and_counted(two):
    first, _ = two(answers=(40, 0))
    items = first.store.load_items()
    first.store.add_items(
        [
            Item(i, items[i].label, items[i].meta | {"fragments": {"sound": "none"}})
            for i in ("i0", "i1", "i2")
        ]
    )
    found = sides(first)[0]
    assert len(found.ids) == 117 and not {"i0", "i1", "i2"} & set(found.ids)
    assert found.left_out + len(found.data) == 40
    with pytest.raises(transfer.NotComparable, match="Its inputs"):
        sides(first, part="sound")


def test_domains_need_a_model_in_common(two):
    first, second = two(answers=(0, 0), families=10)
    run = next((second.dir / "derived" / "vectors").iterdir()) / "recipe.json"
    run.write_text(run.read_text().replace("qwen-test", "another"))
    with pytest.raises(transfer.NotComparable, match="no vector model that every"):
        transfer.shared_model([Study("a", first.dir), Study("b", second.dir)])


def test_slow_a_property_liked_in_both_is_called_shared(two):
    worlds = two(1.0, answers=(120, 90))
    for w in worlds:
        rows = [
            {"name": f"way {k}", "pairs": [[c, "ocean"], [c, "spiral"]]}
            for k, c in enumerate(CONCEPTS[:4])
        ]
        (w.dir / "contrasts.json").write_text(json.dumps(rows))
    found = transfer.shared_properties(sides(*worlds), MODEL)
    assert found["way 0"]["reading"] == "shared"
    steps = [r["worth_per_step"] for r in found["way 0"]["domains"].values()]
    assert min(steps) > 0
    # The same name for other phrases is another question.
    path = worlds[1].dir / "contrasts.json"
    path.write_text(path.read_text().replace('"spiral"', '"fog"'))
    assert not transfer.shared_properties(sides(*worlds), MODEL)


def test_the_command_reports_both_ways_and_keeps_the_result(two, capsys):
    first, second = two(answers=(12, 0), families=10)
    root = first.dir.parent
    parser = __import__("argparse").ArgumentParser()
    cli.add_commands(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["transfer", "a", "b"])
    assert cli.dispatch(args, lambda name: root / name) == 0
    said = capsys.readouterr().out
    assert "a to b" in said and "b to a" in said and "Too little to say" in said
    path = said.rsplit("report: ", 1)[1].strip()
    report = json.loads(open(path).read())
    assert report["domains"] == ["a", "b"]
    assert set(report["inputs"]) == {"a", "b"}
    assert words.transfer(report)
    for wrong in (
        ["transfer", "a"],
        ["transfer", "a", "gone"],
        ["transfer", "a", "b:x"],
    ):
        assert cli.dispatch(parser.parse_args(wrong), lambda name: root / name) != 0
