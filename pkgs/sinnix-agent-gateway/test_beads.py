"""Beads actions against a real stock `bd serve` on a scratch store.

One store and one server per module: `bd init` in server mode inside a fresh
git repository, its Dolt server and `bd serve` started here and stopped at
the end. `bd` on PATH must be the stock binary the host installs.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import pytest
from conftest import call, ok
from sinnix_agent_gateway import server as server_module
from sinnix_agent_gateway.actions import beads as actions
from sinnix_agent_gateway.app import create_server
from sinnix_agent_gateway.beads import BeadsError, BeadsService, filters_to_expression
from sinnix_agent_gateway.config import (
    GatewayConfig,
    ProjectConfig,
    TaskAuthorityConfig,
)
from sinnix_agent_gateway.contracts import VerbFamily

BD = shutil.which("bd")
pytestmark = pytest.mark.skipif(BD is None, reason="stock bd is not on PATH")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# The authenticated caller a write is bound to; the store's own environment and
# Git identity are "fixture", which a write must never be attributed to.
AGENT = "sinnix-gateway:operator:wfr_test"


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.workspace = root / "store" / ".beads"
        self.env = {
            "HOME": str(root / "home"),
            "PATH": os.environ["PATH"],
            "BD_NON_INTERACTIVE": "1",
            "BEADS_ACTOR": "fixture",
            "GIT_AUTHOR_NAME": "fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        }

    def bd(self, *args: str) -> dict:
        result = subprocess.run(
            [BD, "--json", *args],
            cwd=self.root / "store",
            env=self.env,
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        return json.loads(result.stdout)


@pytest.fixture(scope="module")
def stock(tmp_path_factory: pytest.TempPathFactory):
    root = tmp_path_factory.mktemp("beads-stock")
    (root / "home").mkdir()
    (root / "store").mkdir()
    store = Store(root)
    subprocess.run(["git", "init", "-q"], cwd=root / "store", env=store.env, check=True)
    subprocess.run(
        [
            BD,
            "init",
            "-p",
            "fx",
            "--server",
            "--server-port",
            str(free_port()),
            "--non-interactive",
        ],
        cwd=root / "store",
        env=store.env,
        capture_output=True,
        check=True,
        timeout=180,
    )
    serve = None
    try:
        subprocess.run(
            [BD, "dolt", "start"],
            cwd=root / "store",
            env=store.env,
            capture_output=True,
            timeout=120,
        )
        ids = {
            name: store.bd("create", title, "--type", "task", "-p", str(priority))["id"]
            for name, title, priority in (
                ("alpha", "Alpha review task", 1),
                ("beta", "Beta follow-up", 2),
                ("gamma", "Gamma blocked work", 2),
                ("delta", "Delta deferred idea", 3),
            )
        }
        store.bd("dep", "add", ids["gamma"], ids["beta"])
        store.bd("update", ids["delta"], "--status", "deferred")
        store.bd("comment", ids["alpha"], "first comment")
        tokens = root / "run" / "beads-serve"
        tokens.mkdir(parents=True)
        (tokens / "fx.token").write_text(secrets.token_hex(16) + "\n")
        port = free_port()
        serve = subprocess.Popen(
            [
                BD,
                "serve",
                "--addr",
                f"127.0.0.1:{port}",
                "--auth-token-file",
                str(tokens / "fx.token"),
            ],
            cwd=store.workspace,
            env={**store.env, "BEADS_DIR": str(store.workspace)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 60
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2)
                break
            except OSError as exc:
                if time.monotonic() > deadline or serve.poll() is not None:
                    raise RuntimeError("bd serve did not start") from exc
                time.sleep(0.2)
        config = GatewayConfig(
            state_dir=root / "state",
            projects={
                "fx": ProjectConfig(
                    project_id="fx",
                    path=root / "checkout",
                    task_authority=TaskAuthorityConfig(
                        owner="beads",
                        workspace=store.workspace,
                        database=store.workspace / "dolt",
                        serve_port=port,
                    ),
                )
            },
        )
        yield BeadsService(config, token_dir=tokens), ids, store
    finally:
        if serve is not None:
            serve.send_signal(signal.SIGTERM)
            try:
                serve.wait(20)
            except subprocess.TimeoutExpired:
                serve.kill()
        subprocess.run(
            [BD, "dolt", "stop"],
            cwd=root / "store",
            env=store.env,
            capture_output=True,
            timeout=60,
        )
        # `bd serve` leaves its database proxy running; end that too.
        try:
            proxy = json.loads((store.workspace / "dolt" / "proxy.pid").read_text())
            os.kill(proxy["pid"], signal.SIGTERM)
        except (OSError, ValueError, KeyError):
            pass


def test_get_returns_stock_issue_with_requested_includes(stock):
    beads, ids, _ = stock
    issue = beads.get("fx", ids["alpha"], includes=["comments"])
    assert issue["id"] == ids["alpha"]
    assert isinstance(issue["revision"], str)
    assert [comment["text"] for comment in issue["comments"]] == ["first comment"]
    blocked = beads.get("fx", ids["beta"], includes=["dependents"])
    assert [row["id"] for row in blocked["dependents"]] == [ids["gamma"]]


def test_get_refuses_what_the_http_api_does_not_serve(stock):
    beads, ids, _ = stock
    with pytest.raises(BeadsError) as refused:
        beads.get("fx", ids["alpha"], includes=["history"])
    assert refused.value.code == "unsupported_capability"
    with pytest.raises(BeadsError) as missing:
        beads.get("fx", "fx-nothere")
    assert missing.value.code == "not_found"
    assert missing.value.details["owner_error"]["code"] == "not_found"


def test_views_are_stocks_own_lists(stock):
    beads, ids, store = stock
    ready = {row["id"] for row in beads.rows("fx", view="ready")}
    assert ready == {row["id"] for row in store.bd("ready", "--limit", "0")}
    assert ids["gamma"] not in ready
    assert [row["id"] for row in beads.rows("fx", view="deferred")] == [ids["delta"]]
    every = beads.rows("fx", view="all", order={"field": "id", "reverse": False})
    assert [row["id"] for row in every] == sorted(ids.values())
    recent = beads.rows("fx", view="recent")
    assert ids["delta"] in {row["id"] for row in recent}


def test_query_expression_filters_and_aggregate(stock):
    beads, ids, _ = stock
    rows = beads.rows("fx", expression="priority<=1")
    assert [row["id"] for row in rows] == [ids["alpha"]]
    titled = beads.rows(
        "fx", filters={"title": {"op": "contains", "value": "follow-up"}}
    )
    assert [row["id"] for row in titled] == [ids["beta"]]
    assert (
        filters_to_expression(
            {"status": {"op": "ne", "value": "closed"}, "title": "a b"}
        )
        == '(status!=closed AND title="a b")'
    )
    counted = beads.shape(
        beads.rows("fx", view="all"), "summary", {"group_by": ["status", "priority"]}
    )
    assert counted["total"] == 4
    assert {"status": "deferred", "priority": 3, "count": 1} in counted["groups"]


def test_a_refused_query_is_an_error_not_an_empty_page(stock):
    beads, _, _ = stock
    with pytest.raises(BeadsError) as refused:
        beads.query(project_ids=["fx"], expression="title~x")
    assert refused.value.code == "invalid_request"
    assert refused.value.details["owner_error"]["param"] == "q"


def test_query_pages_one_result_through_cursors(stock):
    beads, ids, _ = stock
    first = beads.query(project_ids=["fx"], view="all", order={"field": "id"}, limit=3)
    assert first["page"]["total"] == 4 and len(first["items"]) == 3
    rest = beads.query(
        project_ids=["fx"],
        view="all",
        order={"field": "id"},
        limit=3,
        cursor=first["page"]["next_cursor"],
    )
    assert [row["id"] for row in first["items"] + rest["items"]] == sorted(ids.values())
    assert "description" not in first["items"][0]


def test_guarded_update_and_stale_refusal(stock):
    beads, ids, _ = stock
    revision = beads.get("fx", ids["beta"])["revision"]
    batch = {
        "kind": "update",
        "update": {
            "target": {"id": ids["beta"]},
            "expected_version": revision,
            "patch": {"title": "Beta guarded"},
        },
    }
    beads.write("fx", "applyBatch", {"items": [batch]}, actor=AGENT)
    assert beads.get("fx", ids["beta"])["title"] == "Beta guarded"
    with pytest.raises(BeadsError) as stale:
        beads.write("fx", "applyBatch", {"items": [batch]}, actor=AGENT)
    assert stale.value.code == "precondition_failed"
    assert stale.value.details["owner_error"]["expected_version"] == revision


def test_batch_is_rolled_back_when_its_second_item_is_refused(stock):
    beads, ids, _ = stock
    before = beads.get("fx", ids["alpha"])
    items = [
        {
            "kind": "update",
            "update": {
                "target": {"id": ids["alpha"]},
                "expected_version": before["revision"],
                "patch": {"title": "Changed"},
            },
        },
        {
            "kind": "update",
            "update": {
                "target": {"id": ids["beta"]},
                "expected_version": "12345",
                "patch": {"title": "Changed"},
            },
        },
    ]
    with pytest.raises(BeadsError) as refused:
        beads.write("fx", "applyBatch", {"items": items}, actor=AGENT)
    assert refused.value.details["owner_error"]["item_index"] == 1
    after = beads.get("fx", ids["alpha"])
    assert after["title"] == before["title"] and after["revision"] == before["revision"]


def test_concurrent_appends_keep_both_notes(stock):
    beads, ids, _ = stock

    def append(text: str) -> None:
        beads.write(
            "fx",
            "applyBatch",
            {
                "items": [
                    {
                        "kind": "update",
                        "update": {
                            "target": {"id": ids["gamma"]},
                            "patch": {"append_notes": text},
                        },
                    }
                ],
            },
            actor=text,
        )

    writers = [threading.Thread(target=append, args=(f"writer-{n}",)) for n in (1, 2)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()
    notes = beads.get("fx", ids["gamma"])["notes"]
    assert "writer-1" in notes and "writer-2" in notes


def test_create_and_remove_dependency(stock):
    beads, ids, _ = stock
    created = beads.write(
        "fx",
        "createIssue",
        {"title": "Epsilon", "issue_type": "task", "priority": 2},
        actor=AGENT,
    )
    assert created["id"].startswith("fx-")
    removed = beads.write(
        "fx",
        "removeDependency",
        {"issue_id": ids["gamma"], "depends_on_id": ids["beta"]},
        actor=AGENT,
    )
    assert removed == {"removed": True}
    assert ids["gamma"] in {row["id"] for row in beads.rows("fx", view="ready")}


def test_status_and_dependency_tree(stock):
    beads, ids, _ = stock
    status = beads.task_authority_status("fx")
    assert (
        status["revision"].endswith(
            "|" + max(ids.values(), key=lambda i: beads.get("fx", i)["updated_at"])
        )
        or "|" in status["revision"]
    )
    assert status["summary"]["total_issues"] >= 4
    tree = beads.dependency_tree("fx", ids["alpha"], max_depth=1)
    assert tree["items"][0]["id"] == ids["alpha"]


def test_read_actions_reach_only_get_endpoints(stock, monkeypatch):
    beads, ids, _ = stock
    methods = []
    original = beads._request

    def record(project_id, method, path, query=None, body=None):
        methods.append(method)
        return original(project_id, method, path, query, body)

    monkeypatch.setattr(beads, "_request", record)
    beads.get("fx", ids["alpha"], includes=["comments", "dependents"])
    beads.query(project_ids=["fx"], view="ready")
    beads.rows("fx", expression="status!=closed")
    beads.task_authority_status("fx")
    beads.dependency_tree("fx", ids["alpha"])
    assert set(methods) == {"GET"}
    families = {action.name: action.family for action in actions.ACTIONS}
    assert families["beads.changeset"] is VerbFamily.CHANGE
    assert all(
        families[name] is not VerbFamily.CHANGE
        for name in ("beads.get", "beads.query", "beads.read")
    )


def test_actions_through_the_gateway_server(stock, monkeypatch):
    beads, ids, _ = stock
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(beads.token_dir.parent))
    monkeypatch.setattr(server_module, "ALL_ACTIONS", actions.ACTIONS)
    server = create_server(beads.config)
    page = ok(
        server,
        "beads.query",
        {"projects": ["fx"], "view": "all", "order": {"field": "id"}, "limit": 2},
    )
    assert page["page"]["total"] >= 4 and len(page["items"]) == 2
    following = ok(
        server,
        "beads.query",
        {
            "projects": ["fx"],
            "view": "all",
            "order": {"field": "id"},
            "limit": 2,
            "cursor": page["page"]["next_cursor"],
        },
    )
    assert following["items"][0]["id"] > page["items"][-1]["id"]
    notes = ok(
        server,
        "beads.get",
        {"target": {"project": "fx", "id": ids["alpha"]}, "projection": "notes"},
    )
    assert set(notes["bead"]) <= {
        "id",
        "title",
        "status",
        "notes",
        "description",
        "design",
        "acceptance_criteria",
        "revision",
    }
    titled = ok(
        server, "beads.get", {"target": {"project": "fx", "title_contains": "Delta"}}
    )
    assert titled["bead_id"] == ids["delta"]
    counted = ok(
        server,
        "beads.read",
        {
            "project": {"project": "fx"},
            "view": "all",
            "aggregate": {"group_by": "status"},
        },
    )
    assert counted["owner_result"]["total"] >= 4
    refused = call(server, "beads.query", {"projects": ["fx"], "expression": "title~x"})
    assert (
        refused["result"]["outcome"] != "ok"
        and refused["error"]["code"] == "invalid_request"
    )
    stale = call(
        server,
        "beads.changeset",
        {
            "project": {"project": "fx"},
            "idempotency_key": "stale-1",
            "body": {
                "items": [
                    {
                        "kind": "update",
                        "update": {
                            "target": {"id": ids["alpha"]},
                            "expected_version": "1",
                            "patch": {"title": "x"},
                        },
                    }
                ],
            },
        },
    )
    assert stale["error"]["code"] == "precondition_failed"


def test_write_is_attributed_to_caller_never_store_identity(stock, monkeypatch):
    beads, _, _ = stock
    sent = []
    request = beads._request

    def record(project_id, method, path, query=None, body=None):
        sent.append(body)
        return request(project_id, method, path, query, body)

    monkeypatch.setattr(beads, "_request", record)
    created = beads.write(
        "fx",
        "createIssue",
        {"title": "Zeta", "issue_type": "task", "priority": 3},
        actor=AGENT,
    )
    assert created["id"].startswith("fx-")
    assert sent == [
        {"title": "Zeta", "issue_type": "task", "priority": 3, "actor": AGENT}
    ]


@pytest.mark.parametrize("actor", ["", "  "])
def test_write_without_authenticated_actor_is_refused(stock, actor):
    beads, _, _ = stock
    with pytest.raises(BeadsError) as refused:
        beads.write(
            "fx", "createIssue", {"title": "Eta", "issue_type": "task"}, actor=actor
        )
    assert refused.value.code == "invalid_request"


def test_body_naming_another_actor_is_refused(stock):
    beads, _, _ = stock
    with pytest.raises(BeadsError) as refused:
        beads.write(
            "fx",
            "createIssue",
            {"actor": "fixture", "title": "Theta", "issue_type": "task"},
            actor=AGENT,
        )
    assert refused.value.code == "invalid_request"
    assert not beads.find_by_title("fx", "Theta")
