"""`list`, `record --next`, `relocate` and the hand-over to the learning package."""

from __future__ import annotations

import argparse
import hashlib
import json

import pytest


def test_learning_commands_reach_the_domain(rank_module, domain, store, capsys):
    assert rank_module.main(["explain", domain]) == 1
    assert "has no items" in capsys.readouterr().err
    store.add_items([rank_module.Item(id=name, label=name) for name in ("a", "b")])
    assert rank_module.main(["explain", domain]) == 0
    out = capsys.readouterr().out
    assert "What you did (observed)" in out
    assert "0 of at least 30 answers" in out
    assert rank_module.main(["export", domain]) == 0


def test_list_names_every_domain(rank_module, domain, store, capsys):
    store.add_items([rank_module.Item(id=i, label=i) for i in "ab"])
    nested = rank_module.Store(rank_module.domain_dir("nested/options"))
    nested.add_items([rank_module.Item(id="x", label="x")])

    rank_module.cmd_list(argparse.Namespace())

    assert capsys.readouterr().out.splitlines() == [
        "nested/options: 1 items, 0 comparisons",
        "wallpaper: 2 items, 0 comparisons",
    ]


def test_record_and_retract_with_next_answer_in_one_call(
    rank_module, domain, store, capsys
):
    """A front end driving a loop gets the recorded id, the next set with item
    metadata, and the evidence from the same process."""
    store.add_items(
        [
            rank_module.Item(id="a", label="option a", meta={"path": "/x/a"}),
            rank_module.Item(id="b", label="option b"),
            rank_module.Item(id="c", label="option c"),
        ]
    )
    parser = rank_module.build_parser()

    args = parser.parse_args(
        ["record", domain, "--set", "a,b", "--winner", "a", "--next"]
    )
    assert args.func(args) == 0
    recorded = json.loads(capsys.readouterr().out)
    assert [c.id for c in store.load_comparisons()] == [recorded["comparison"]]
    following = recorded["next"]
    assert len(following["set"]) == 2
    assert following["evidence"]["operator_comparisons"] == 1
    assert following["evidence"]["settled"] is False
    by_id = {item["id"]: item for item in following["set"]}
    assert "meta" not in by_id.get("b", {}) and "meta" not in by_id.get("c", {})
    if "a" in by_id:
        assert by_id["a"]["meta"] == {"path": "/x/a"}

    args = parser.parse_args(
        ["retract", domain, "--comparison", recorded["comparison"], "--next"]
    )
    assert args.func(args) == 0
    retracted = json.loads(capsys.readouterr().out)
    assert retracted["retracted"] == recorded["comparison"]
    assert retracted["next"]["evidence"]["operator_comparisons"] == 0
    assert store.load_comparisons() == []


def test_next_json_carries_item_metadata(rank_module, domain, store, capsys):
    store.add_items(
        [
            rank_module.Item(id="a", label="option a", meta={"path": "/x/a"}),
            rank_module.Item(id="b", label="option b", meta={"path": "/x/b"}),
        ]
    )
    args = rank_module.build_parser().parse_args(["next", domain, "--json"])
    assert args.func(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert {item["meta"]["path"] for item in payload["set"]} == {"/x/a", "/x/b"}
    assert payload["evidence"]["items"] == 2


def test_next_on_a_scenario_names_the_command_for_one_difference(
    rank_module, domain, store, capsys
):
    store.add_items([rank_module.Item(id=name, label=name) for name in ("a", "b")])
    args = rank_module.build_parser().parse_args(["next", domain, "--json"])
    assert args.func(args) == 0
    plain = capsys.readouterr()
    assert "instead" not in json.loads(plain.out) and not plain.err

    (rank_module.domain_dir(domain) / "scenario.json").write_text("{}")
    assert args.func(args) == 0
    told = capsys.readouterr()
    assert json.loads(told.out)["instead"] == f"sinnix rank scenario {domain} next"
    assert f"sinnix rank scenario {domain} next" in told.err


def test_desktop_runs_compare_in_its_own_app_scope(rank_module, monkeypatch):
    launched = []
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setattr(rank_module.shutil, "which", lambda name: "/bin/" + name)

    class Replaced(Exception):
        pass

    def execvp(path, argv):
        launched.append(argv)
        raise Replaced

    monkeypatch.setattr(rank_module.os, "execvp", execvp)
    with pytest.raises(Replaced):
        rank_module.main(["desktop", "--stash"])
    (argv,) = launched
    assert argv[:2] == ["systemd-run", "--user"]
    assert "--slice=app.slice" in argv
    assert argv[argv.index("--") + 1 :] == ["sinnix-rank-desktop", "--stash"]


def test_relocate_rebinds_by_content_and_keeps_the_old_row(
    rank_module, domain, store, tmp_path, capsys
):
    moved = tmp_path / "pool"
    moved.mkdir()
    digests = {}
    for name in ("one", "two"):
        digest = hashlib.sha256(name.encode()).hexdigest()
        digests[name] = digest
        meta = {"image": f"/gone/{digest}.png", "features": {"luminance": 0.5}}
        store.add_items([rank_module.Item(id=name, label=name, meta=meta)])
    (moved / "renamed.png").write_bytes(b"one")
    # The right name with other bytes is not the registered picture.
    (moved / f"{digests['two']}.png").write_bytes(b"something else")

    argv = ["relocate", domain, "--under", str(moved)]
    assert rank_module.main([*argv, "--dry-run"]) == 1
    assert len(store.items_path.read_text().splitlines()) == 2
    assert rank_module.main(argv) == 1
    assert "rebound 1" in capsys.readouterr().out

    items = store.load_items()
    assert items["one"].meta["image"] == str(moved / "renamed.png")
    assert items["one"].meta["sha256"] == digests["one"]
    assert items["one"].meta["features"] == {"luminance": 0.5}
    assert items["two"].meta["image"].startswith("/gone/")
    rows = [json.loads(line) for line in store.items_path.read_text().splitlines()]
    assert rows[0]["meta"]["image"].startswith("/gone/")
    # Nothing left to move: a second run writes nothing for the resolved item.
    rank_module.main(argv)
    assert len(store.items_path.read_text().splitlines()) == 3
