from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from agentctl import job_queries
from sinnix_agent_gateway.actions import BY_NAME as ACTIONS
from sinnix_agent_gateway.registry import REGISTRY
from sinnix_agent_gateway.runtime import (
    RESOURCE_READERS,
    ProtocolError,
)
from test_actions_jobs import make_server
from test_snapshot_retrieval import read_resource


def test_get_reads_a_canonical_ref_through_the_action_that_owns_the_kind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Red if `resources/read` of a canonical ref has no reader behind it.

    The server registers a template per readable kind; a kind whose reader is
    missing answered every read with an AttributeError instead of data.
    """
    server, runtime, fake = make_server(tmp_path, monkeypatch)

    def read(task_id, config, job_id, **kwargs):
        assert (task_id, config, job_id) == (7, fake.config, None)
        return {
            "task_id": 7,
            "label": "fixture:check",
            "project": "fixture",
            "phase": "succeeded",
            "terminal": True,
            "exit_code": 0,
        }

    monkeypatch.setattr(job_queries, "get_job", read)
    payload = read_resource(server, "sinnix://jobs/7")

    assert payload["kind"] == "job" and payload["action"] == "jobs.get"
    assert payload["ref"] == "sinnix://jobs/7"
    assert payload["data"]["ref"] == "sinnix://jobs/7"
    assert payload["data"]["state"]["phase"] == "succeeded"
    assert not fake.calls

    with pytest.raises(ProtocolError, match="canonical resource was not found"):
        anyio.run(lambda: runtime.read_ref("sinnix://nope/1"))
    with pytest.raises(ProtocolError, match="canonical resource was not found"):
        anyio.run(lambda: runtime.read_ref("sinnix://sessions/claude/abc"))


def test_every_published_resource_template_has_a_reader(tmp_path: Path) -> None:
    """Red if a kind is advertised as a template the gateway cannot read."""
    for kind, (name, _arguments) in RESOURCE_READERS.items():
        assert REGISTRY.resource(kind)
        assert name in ACTIONS, f"{kind} names an action that does not exist"
