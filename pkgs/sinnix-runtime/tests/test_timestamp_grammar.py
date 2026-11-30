"""One UTC grammar across the records this package writes.

The health ledger and the status report are read together. Every producer here
emits ``%Y-%m-%dT%H:%M:%SZ``.

The sentinel test is what makes that structural rather than coincidental: a
producer that goes back to a local ``datetime.now(...)`` spelling never sees
the patched helper, whatever string it happens to format.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from sinnix_runtime import health
from sinnix_runtime import status

UTC_TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
SENTINEL = "1999-12-31T23:59:58Z"

INVENTORY = {
    "schema": "sinnix-runtime-inventory-v2",
    "units": {"safe": {"unit": "safe.service", "manager": "system"}},
}


def _transition(tmp_path: Path) -> dict[str, Any]:
    ledger = tmp_path / "health-transitions.jsonl"
    health.emit_failure(
        "safe",
        "exit-code",
        INVENTORY,
        health.Emitter(tmp_path / "health-state.json", ledger, lambda *_: None),
    )
    return json.loads(ledger.read_text().splitlines()[0])


def test_health_transition_carries_the_utc_grammar(tmp_path: Path) -> None:
    assert UTC_TS.fullmatch(_transition(tmp_path)["ts"])


def test_status_stamps_the_same_grammar(tmp_path: Path) -> None:
    generated = status.compose(
        static_inventory_path=tmp_path / "absent.json",
        list_units=lambda: None,
        read_health=lambda: {},
        read_static=lambda _path: None,
        bd_head=lambda: {"available": False},
    )["generated_at"]
    assert UTC_TS.fullmatch(generated)


def test_health_transitions_stamp_through_the_shared_helper(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(health, "utc_ts", lambda: SENTINEL)
    assert _transition(tmp_path)["ts"] == SENTINEL
