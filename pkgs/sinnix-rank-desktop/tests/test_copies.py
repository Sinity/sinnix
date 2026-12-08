from types import SimpleNamespace

from copies import CopyReview


def test_version_review_keeps_selected_copy_for_third_file():
    items = [
        SimpleNamespace(
            id=str(index),
            scene_id="scene",
            size=100 + index,
            identity={"primary": index == 1},
        )
        for index in range(1, 4)
    ]
    files = {item.id: item for item in items}
    session = SimpleNamespace(
        source=SimpleNamespace(files=files), items={"1": items[0]}
    )
    review = CopyReview(
        session, {"groups": [], "dismissed": [], "fingerprinted": 3, "total": 3}, "2"
    )
    assert [item.id for item in review.pair()] == ["2", "1"]
    review.choose("2")
    files.pop("1")
    assert [item.id for item in review.pair()] == ["2", "3"]
    review.keep_both(*review.pair())
    assert review.pair() == (None, None)
    decisions = {
        "groups": [],
        "dismissed": [],
        "fingerprinted": 3,
        "total": 3,
        "kept_pairs": [["2", "3"]],
    }
    reopened = CopyReview(session, decisions, "")
    assert reopened.pair() == (None, None)
    explicit = CopyReview(session, decisions, "2")
    assert [item.id for item in explicit.pair()] == ["2", "3"]
