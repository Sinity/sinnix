"""What somebody, usually a model, took answers and remarks to mean.

A reading is never evidence and no fit uses it. It names the answers it came
from and who made it, and it can be replaced or withdrawn. Losing them all
loses no answer.
"""

from __future__ import annotations

from .store import Store, append_log, read_log


def _path(store: Store):
    return store.domain_dir / "readings.jsonl"


def add(
    store: Store,
    about: list[str],
    by: str,
    text: str,
    topic: str | None = None,
    replaces: str | None = None,
) -> str:
    if not about or not by.strip() or not text.strip():
        raise ValueError("a reading needs answers, an author and a text")
    unknown = set(about) - read_log(store.comparisons_path).seen_ids
    if unknown:
        raise ValueError(f"no such answer: {', '.join(sorted(unknown))}")
    if replaces is not None and replaces not in read_log(_path(store)).seen_ids:
        raise ValueError(f"no such reading: {replaces}")
    row = {"about": about, "by": by, "text": text}
    row |= {"topic": topic} if topic else {}
    row |= {"replaces": replaces} if replaces else {}
    return append_log(_path(store), row)


def current(store: Store) -> list[dict]:
    """Readings nobody replaced. `rests_on_undone` names answers that no longer
    count, so the reading should be made again."""
    log = read_log(_path(store))
    replaced = {r["replaces"] for r in log.live if r.get("replaces")}
    live = {r["id"] for r in read_log(store.comparisons_path).live}
    return [
        r | {"rests_on_undone": [a for a in r["about"] if a not in live]}
        for r in log.live
        if r["id"] not in replaced
    ]


def withdraw(store: Store, reading_id: str) -> str:
    return append_log(_path(store), {"delete": reading_id})
