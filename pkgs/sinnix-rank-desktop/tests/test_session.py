from pathlib import Path

import pytest
from rank_core import Item as RankItem
from session import DomainSource, Item, LocalSource, Session, comparison_title


def displayed(session):
    return tuple(item and item.id for item in session.pair)


def test_largest_local_reopens_with_winner_and_supports_undo(tmp_path, monkeypatch):
    monkeypatch.setenv("SINNIX_RANK_ROOT", str(tmp_path / "domains"))
    folder = tmp_path / "images"
    folder.mkdir()
    for index in range(5):
        (folder / f"{index}.png").write_bytes(b"0" * (index + 1))
    source = LocalSource([folder])
    state = tmp_path / "state"
    session = Session(source, state_root=state)
    largest, second = session.pair
    assert (Path(largest.path).name, Path(second.path).name) == ("4.png", "3.png")
    assert (session.status, session.progress, session.progress_label) == (
        "",
        (2, 5),
        "2 of 5 shown",
    )
    with pytest.raises(RuntimeError, match="already open"):
        Session(source, state_root=state)
    session.prefer(1)
    assert session.status == "Preferred right · next file on left"
    assert session.progress == (3, 5)
    assert session.pair[1] == second
    assert Path(session.pair[0].path).name == "2.png"
    assert len(source.comparisons()) == 1
    prior = displayed(session)
    session.close()

    resumed = Session(source, state_root=state)
    assert displayed(resumed) == prior
    assert resumed.can_undo
    resumed.undo()
    assert resumed.status == "Undid prefer right"
    assert displayed(resumed) == (largest.id, second.id)
    assert not source.comparisons()
    resumed.skip()
    assert [Path(item.path).name for item in resumed.pair] == ["2.png", "1.png"]
    resumed.close()


def test_informative_domain_uses_existing_store_for_tie(tmp_path, monkeypatch):
    monkeypatch.setenv("SINNIX_RANK_ROOT", str(tmp_path / "domains"))
    source = DomainSource("demo")
    source.store.add_items([RankItem(str(i), f"Choice {i}", {}) for i in range(4)])
    session = Session(source, state_root=tmp_path / "state")
    initial = displayed(session)
    session.tie()
    assert session.status == "Recorded a tie"
    assert session.progress_label == "2 pairs shown · 4 items"
    (judgment,) = source.comparisons()
    assert tuple(judgment.set) == initial
    assert judgment.winner is None
    assert displayed(session) != initial
    session.undo()
    assert displayed(session) == initial
    assert not source.comparisons()
    session.close()


class Library:
    title = "Library fixture"
    scope = "vr"
    order = "largest"
    key = "fixture"
    can_scope = True
    can_delete = True

    def __init__(self):
        self.removed = set()
        self.attempts = []

    def load(self, scope):
        result = []
        for i in range(1, 7):
            if str(i) in self.removed:
                continue
            identity = {"id": str(i), "path": f"/grid_{i}.mp4"}
            versions = ({"id": "100", "path": "/grid_copy.mp4"},) if i == 3 else ()
            result.append(
                Item(str(i), f"Grid {i}", size=i, identity=identity, versions=versions)
            )
        imported = {"pair": {"left": "3", "right": "4"}, "seen": ["5", "6", "3", "4"]}
        return result, imported if scope == "vr" else None

    def delete(self, files):
        ids = [file["id"] for file in files]
        self.attempts.append(ids)
        result = {}
        for item_id in ids:
            if item_id == "4" and len(self.attempts) == 1:
                result[item_id] = {"removed": False, "error": "Permission denied"}
            else:
                result[item_id] = {"removed": True}
                self.removed.add(item_id)
        return result


def test_import_and_partial_delete_reopen_for_retry(tmp_path):
    library = Library()
    session = Session(library, state_root=tmp_path)
    assert displayed(session) == ("3", "4")
    with pytest.raises(ValueError, match="outside"):
        session.delete(["6"])
    session.delete(["3", "4"])
    assert "Permission denied" in session.status
    assert displayed(session) == (None, "4")
    session.close()

    resumed = Session(library, state_root=tmp_path)
    assert displayed(resumed) == (None, "4")
    resumed.delete(["4"])
    assert displayed(resumed) == ("2", "1")
    assert library.attempts == [["3", "4"], ["4"]]
    resumed.set_scope("all")
    assert displayed(resumed) == ("6", "5")
    resumed.set_scope("vr")
    assert displayed(resumed) == ("2", "1")
    resumed.close()


def test_title_keeps_ordered_file_ids_and_filename_endings():
    left = Item("25", "Start\n" + "x" * 100 + "_left.mp4", scene_id="1")
    right = Item("14", "Right.mp4", scene_id="2")
    title = comparison_title("Library", (left, right))
    assert title.startswith("Compare · Library · L #25 Start ")
    assert "\n" not in title and "_left.mp4 · R #14 Right.mp4" in title
    assert (
        comparison_title("Library", (None, right))
        == "Compare · Library · L empty · R #14 Right.mp4"
    )
    assert comparison_title("", (None, None)) == "Compare"


def test_file_comment_follows_file_across_filters_and_restart(tmp_path):
    source = Library()
    with_comment = Session(source, state_root=tmp_path)
    with_comment.save_comment("3", "Line one\nLine two")
    with_comment.set_scope("all")
    assert with_comment.comment("3") == "Line one\nLine two"
    assert not with_comment.comment("4")
    with_comment.close()

    restored = Session(source, state_root=tmp_path)
    assert restored.comment("3") == "Line one\nLine two"
    restored.save_comment("3", "")
    restored.close()

    cleared = Session(source, state_root=tmp_path)
    assert cleared.comment("3") == ""
    cleared.close()


def test_stash_ranks_scenes_and_migrates_an_old_file_pass(tmp_path):
    from session import StashSource

    source = StashSource(["adapter"])
    source.files = {
        "1": Item(
            "1",
            "Primary",
            scene_id="10",
            size=10,
            projection_kind="vr",
            identity={"primary": True},
        ),
        "2": Item("2", "Alternative", scene_id="10", size=20, projection_kind="vr"),
        "3": Item("3", "Second scene", scene_id="20", size=30, projection_kind="vr"),
    }
    source.passes = {"vr": {"pair": {"left": "1", "right": "2"}, "seen": ["1", "2"]}}
    session = Session(source, state_root=tmp_path)
    try:
        assert displayed(session) == ("1", "3")
        assert session.progress == (2, 2)
        assert len(source.files) == 3
    finally:
        session.close()


def test_stash_copy_removal_preserves_scene_and_undo_across_reopen(tmp_path):
    from session import StashSource

    source = StashSource(["adapter"])
    source.passes = {}
    source.files = {
        "1": Item(
            "1",
            "Primary",
            scene_id="10",
            size=50,
            projection_kind="vr",
            identity={"primary": True},
        ),
        "2": Item("2", "Alternative", scene_id="10", size=20, projection_kind="vr"),
        "3": Item("3", "Second scene", scene_id="20", size=30, projection_kind="vr"),
        "4": Item("4", "Challenger", scene_id="30", size=15, projection_kind="vr"),
    }
    source.record = lambda *_args: True
    undone = []
    source.undo = undone.append
    session = Session(source, state_root=tmp_path)
    assert displayed(session) == ("1", "3")
    session.prefer(0)
    assert displayed(session) == ("1", "4")
    session.close()

    source.files.pop("1")
    resumed = Session(source, state_root=tmp_path)
    try:
        assert displayed(resumed) == ("2", "4")
        assert set(resumed.slot["seen"]) == {"2", "3", "4"}
        resumed.undo()
        assert displayed(resumed) == ("2", "3")
        assert len(undone) == 1
    finally:
        resumed.close()


@pytest.mark.parametrize("order", ["largest", "informative"])
def test_stash_targeted_scene_merge_preserves_survivor(tmp_path, order):
    from session import StashSource

    source = StashSource(["adapter"])
    source.passes = {}
    source.files = {
        "1": Item("1", "Removed scene", scene_id="10", size=40, projection_kind="vr"),
        "2": Item("2", "Surviving scene", scene_id="20", size=30, projection_kind="vr"),
        "3": Item("3", "Challenger", scene_id="30", size=20, projection_kind="vr"),
    }
    session = Session(source, state_root=tmp_path)
    try:
        session.order = order
        session.slot.update(current=["1", "2"], seen=["1", "2"], pairs=[["1", "2"]])
        session.save()

        def roster(op, *, scenes):
            assert op == "roster" and scenes == ["10", "20"]
            return {
                "groups": [
                    {
                        "id": "20",
                        "play_count": 0,
                        "files": [
                            {
                                "id": "2",
                                "basename": "Surviving scene",
                                "path": "/fixture.mp4",
                                "size": 30,
                                "kind": "vr",
                                "projection": "equirect",
                                "primary": True,
                            },
                        ],
                    }
                ],
                "origin": "http://localhost",
                "scene_aliases": {"10": "20"},
            }

        source.call = roster
        source.reconcile(["10", "20"])
        session.refresh(reconcile=False)
        assert source.scene("10") == "20"
        assert displayed(session) == ("2", "3")
        if order == "largest":
            assert session.slot["seen"] == ["2", "3"]
        else:
            assert session.slot["pairs"] == [["2", "3"]]
    finally:
        session.close()


def test_stash_tag_scopes_resume_independent_passes(tmp_path):
    from session import StashSource

    source = StashSource(["adapter"])
    source.files = {
        str(i): Item(str(i), f"Clip {i}", scene_id=str(i), size=i, projection_kind=kind)
        for i, kind in enumerate(("flat", "flat", "flat", "flat", "vr"), 1)
    }
    source.tags = {
        str(i): [{"id": 17, "name": "Night", "aliases": ["Dark"]}] for i in (1, 2, 5)
    }
    source.facets = {
        "1": {"tag:17": "Night", "performer:3": "Person"},
        "2": {"tag:17": "Night", "performer:3": "Person"},
        "3": {"untagged": "No tags"},
        "4": {"untagged": "No tags"},
        "5": {"tag:17": "Night"},
    }
    source.passes = {}
    session = Session(source, state_root=tmp_path)
    try:
        session.set_scope("flat")
        original = displayed(session)
        assert original == ("4", "3")
        assert session.collections == [
            {"id": "", "label": "All tags", "count": 4, "aliases": []},
            {"id": "untagged", "label": "No tags", "count": 2, "aliases": []},
            {"id": "tag:17", "label": "Night", "count": 2, "aliases": ["Dark"]},
        ]
        session.set_collection("tag:17")
        assert displayed(session) == ("2", "1")
        session.skip()
        assert session.can_undo
        session.set_collection("")
        assert displayed(session) == original
        assert not session.can_undo
        session.set_collection("tag:17")
        session.set_scope("vr")
        assert session.collection == ""
        session.set_scope("flat")
        assert session.collection == "tag:17"
        session.undo()
        assert displayed(session) == ("2", "1")
        session.saved_views = [
            {
                "name": "Fixture",
                "kind": "video",
                "order": "largest",
                "filter": "performer:3+tag:17",
            }
        ]
        session.set_scope("vr")
        session.open_view("Fixture")
        assert session.scope == "flat" and session.collection == "performer:3+tag:17"
        assert displayed(session) == ("2", "1")
        session.set_scope("all")
        with pytest.raises(ValueError, match="Select Flat or VR"):
            session.tie()
    finally:
        session.close()


def test_decision_interrupted_after_recording_is_finished_once(tmp_path, monkeypatch):
    """A crash after the comparison commits but before progress is saved must
    not let the same operator decision count twice, and must stay undoable."""
    monkeypatch.setenv("SINNIX_RANK_ROOT", str(tmp_path / "domains"))
    folder = tmp_path / "images"
    folder.mkdir()
    for index in range(4):
        (folder / f"{index}.png").write_bytes(b"0" * (index + 1))
    source = LocalSource([folder])
    state = tmp_path / "state"
    session = Session(source, state_root=state)
    shown = displayed(session)

    def crash(*_args, **_kwargs):
        raise SystemExit("power lost")

    monkeypatch.setattr(session, "finish", crash)
    with pytest.raises(SystemExit):
        session.prefer(1)
    assert len(source.comparisons()) == 1
    session.close()

    resumed = Session(source, state_root=state)
    assert len(source.comparisons()) == 1
    assert displayed(resumed) != shown
    assert resumed.can_undo
    resumed.undo()
    assert not source.comparisons()
    assert displayed(resumed) == shown
    resumed.close()
