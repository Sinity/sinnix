"""A domain's evidence as lines that stand alone, and back again.

Every answer names its question and describes what was shown, so a copy of
`comparisons.jsonl` is enough to restore a domain: no database, index or item
registry is needed. `lines` adds what else was recorded and cannot be computed
again. `merge` reads either.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Iterable, Iterator
from pathlib import Path

from sinnix_lib.atomic import atomic_publish
from sinnix_lib.ledger import append_jsonl_records

from .store import VALID_KINDS, Item, Store, cite, describe, read_records

#: Other logs of a domain that are recorded and not computed.
LOGS = ("hypotheses.jsonl", "readings.jsonl")
SETTINGS = ("domain.json", "concepts.json", "contrasts.json", "scenario.json")


def lines(store: Store) -> Iterator[dict]:
    """Settings, items, answers with their undos in the order recorded, and the
    other logs. Items are listed for those that were never shown."""
    for name in SETTINGS:
        path = store.domain_dir / name
        if path.exists():
            yield {"settings": name, "value": json.loads(path.read_text())}
    items = store.load_items()
    for item in items.values():
        yield {"item": describe(item)}
    for row in read_records(store.comparisons_path):
        if "set" in row and "shown" not in row:
            # Recorded before answers described their items: this is what the
            # items are now, which is not proof of what was shown.
            row = row | {
                "shown": [
                    describe(items[i]) | {"described": "later"}
                    if i in items
                    else {"id": i}
                    for i in map(str, row["set"])
                ]
            }
        yield row
    for name in LOGS:
        for row in read_records(store.domain_dir / name):
            yield {"log": name, "row": row}


def problem(row: object) -> str | None:
    """Why a line cannot be evidence, or None."""
    if not isinstance(row, dict):
        return "not a JSON object"
    if "settings" in row:
        good = row["settings"] in SETTINGS and "value" in row
        return None if good else f"unknown settings {row['settings']!r}"
    if "log" in row:
        good = row["log"] in LOGS and isinstance(row.get("row"), dict)
        return None if good else f"unknown log {row['log']!r}"
    if "item" in row:
        told = row["item"]
        if not isinstance(told, dict) or not (told.get("id") and told.get("label")):
            return "an item without id or label"
        return _problem_shown([told], [told["id"]])
    if not isinstance(row.get("id"), str) or not row["id"]:
        return "no id; without one a second import would count it twice"
    if not _is_utc(row.get("at")):
        return "`at` is not a UTC time such as 2026-01-31T12:00:00Z"
    if "delete" in row:
        return None if isinstance(row["delete"], str) else "`delete` names no record"
    kind, members = row.get("kind"), row.get("set")
    if kind not in VALID_KINDS:
        return f"unknown kind {kind!r}"
    if not isinstance(members, list) or not all(isinstance(m, str) for m in members):
        return "`set` is not a list of item ids"
    if len(set(members)) != len(members):
        return "an item is shown against itself"
    if kind == "remark" and not row.get("said"):
        return "a remark without words"
    if kind != "remark" and len(members) < 2:
        return "fewer than two items were shown"
    if kind == "pair" and len(members) != 2:
        return "a pair of more than two items"
    winner = row.get("winner")
    if winner is not None and (kind not in ("pair", "choice-set")):
        return f"a {kind} cannot have a winner"
    if winner is None and kind == "choice-set":
        return "a choice-set without a winner"
    if winner is not None and winner not in members:
        return "the winner was not shown"
    if not isinstance(row.get("provenance") or {}, dict):
        return "`provenance` is not an object"
    return _problem_shown(row.get("shown"), members)


def _problem_shown(shown, members) -> str | None:
    if shown is None:
        return None
    if not isinstance(shown, list) or not all(isinstance(s, dict) for s in shown):
        return "`shown` is not a list of items"
    if [s.get("id") for s in shown] != members:
        return "`shown` and `set` name different items, or in another order"
    for s in shown:
        if not isinstance(s.get("meta") or {}, dict):
            return f"{s['id']}: `meta` is not an object"
        meta, content = s.get("meta") or {}, s.get("content")
        if content is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", content):
            return f"{s['id']}: `content` is not sha256: and 64 hex digits"
        if content and meta.get("sha256") not in (None, content[7:]):
            return f"{s['id']}: two different content hashes"
        refs = meta.get("refs", [])
        if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
            return f"{s['id']}: `refs` is not a list of texts"
    return None


def _is_utc(at: object) -> bool:
    try:
        return isinstance(at, str) and at.endswith("Z") and bool(_parsed(at))
    except ValueError:
        return False


def _parsed(at: str) -> dt.datetime:
    return dt.datetime.fromisoformat(at)


def _same_answer(a: dict, b: dict) -> bool:
    keys = ("delete", "kind", "set", "winner", "said")
    question = [(r.get("provenance") or {}).get("question") for r in (a, b)]
    # Only a description made with the answer says what was shown.
    content = [
        [None if "described" in s else s.get("content") for s in r.get("shown") or []]
        for r in (a, b)
    ]
    shown = all(x == y or None in (x, y) for x, y in zip(*content, strict=False))
    return (
        all(a.get(k) == b.get(k) for k in keys) and question[0] == question[1] and shown
    )


def merge(store: Store, rows: Iterable[object]) -> dict[str, int]:
    """Add what the domain does not have yet; into an empty one, a restore.

    All lines are checked before any is written. Lines are kept as they are,
    fields this program does not know included. Items registered before are
    left alone; an answer keeps its own description of what was shown. An old
    answer without one is kept too, but counted: unless its items are
    registered, no reader can tell what it was about.
    """
    rows = list(rows)
    have = {r["id"]: r for r in read_records(store.comparisons_path) if "id" in r}
    faults, fresh = [], []
    for n, row in enumerate(rows, 1):
        if fault := problem(row):
            faults.append(f"line {n}: {fault}")
        elif "id" in row:
            if row["id"] not in have:
                have[row["id"]] = row
                fresh.append(row)
            elif not _same_answer(have[row["id"]], row):
                faults.append(f"line {n}: {row['id']} is recorded with another answer")
    if faults:
        raise ValueError("\n".join(faults))

    registered = store.load_items()
    listed = [_item(r["item"]) for r in rows if "item" in r]
    items = [i for i in listed if i.id not in registered]
    registered |= {i.id: i for i in items}
    latest: dict[str, Item] = {}
    differ = set()
    for row in fresh:
        for told in row.get("shown") or []:
            if "label" not in told:
                continue
            item = _item(told)
            if item.id in registered:
                if cite(registered[item.id]) != cite(item):
                    differ.add(item.id)
            elif latest.get(item.id) != item:
                latest[item.id] = item
                items.append(item)
    # Items first: if this stops in between, running it again completes it.
    store.add_items(items)
    append_jsonl_records(store.comparisons_path, fresh, fsync=True)
    registered |= latest
    unclear = [r for r in fresh if any(i not in registered for i in r.get("set") or [])]
    others = 0
    for name in LOGS:
        path = store.domain_dir / name
        known = {_canonical(r) for r in read_records(path)}
        new = [
            r["row"]
            for r in rows
            if r.get("log") == name and _canonical(r["row"]) not in known
        ]
        if new:
            append_jsonl_records(path, new, fsync=True)
        others += len(new)
    settings = 0
    for row in rows:
        path: Path = store.domain_dir / str(row.get("settings"))
        if "settings" in row and not path.exists():
            text = json.dumps(row["value"], indent=2) + "\n"
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_publish(path, text.encode(), fsync=True)
            settings += 1
    return {
        "answers": sum("delete" not in r for r in fresh),
        "undos": sum("delete" in r for r in fresh),
        "already_there": sum("id" in r for r in rows) - len(fresh),
        "items": len({i.id for i in items}),
        "items_registered_with_other_content": len(differ),
        "answers_about_unknown_items": len(unclear),
        "undos_of_unknown_answers": sum(
            "delete" in r and r["delete"] not in have for r in fresh
        ),
        "other_records": others,
        "settings": settings,
    }


def _item(told: dict) -> Item:
    item = Item(told["id"], told["label"], dict(told.get("meta") or {}))
    if told.get("content") and told["content"] != cite(item):
        item.meta["sha256"] = told["content"][7:]
    return item


def _canonical(row: dict) -> str:
    return json.dumps(row, sort_keys=True)
