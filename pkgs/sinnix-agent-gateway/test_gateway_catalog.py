from __future__ import annotations

from dataclasses import replace

import pytest
from sinnix_agent_gateway import actions as action_set
from sinnix_agent_gateway.action import Action


def test_catalog_hash_includes_examples_and_affordances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    action = action_set.BY_NAME["gateway.status"]
    rows = list(action_set.ALL_ACTIONS)
    rows[rows.index(action)] = replace(
        action, next_actions=("gateway.catalog", "gateway.status"), examples=()
    )

    action_set.catalog_hash.cache_clear()
    baseline = action_set.catalog_hash()
    monkeypatch.setattr(action_set, "ALL_ACTIONS", tuple(rows))
    # A changed action set belongs to a new process, with an empty cache.
    action_set.catalog_hash.cache_clear()
    try:
        assert action_set.catalog_hash() != baseline
    finally:
        action_set.catalog_hash.cache_clear()


def test_catalog_digest_reuses_startup_result(monkeypatch: pytest.MonkeyPatch) -> None:
    action_set.catalog_hash.cache_clear()
    expected = action_set.catalog_hash()

    def unexpected(_self):
        raise AssertionError("warm catalog requests must not rebuild catalog rows")

    monkeypatch.setattr(Action, "catalog_row", unexpected)
    try:
        assert action_set.catalog_hash() == expected
        assert action_set.catalog_hash() == expected
    finally:
        action_set.catalog_hash.cache_clear()
