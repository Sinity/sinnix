"""Exercise hosted submissions with real Git refs and inert provider clients."""

import json
import os
import signal
import stat
import subprocess
import sys
import time

import pytest
from agentctl import (
    cli,
    cloud_client,
    cloud_observe,
    cloud_receipts,
    exits,
)
from agentctl.cloud_submissions import UNATTENDED
from conftest import child_environment

URL = "https://claude.ai/code/session_01AbC"
CREATED = f"""
print("Created cloud session: like https://claude.ai/code/session_other")
print("View: {URL}?from=cli&m=0")
print("Resume with: claude --teleport session_01AbC")
"""
THREAD = """
import json
def event(**fields): print(json.dumps(fields), flush=True)
event(type="thread.started", thread_id="019a-thread")
event(type="turn.started")
"""

CLIENT = """#!{python}
import os, subprocess, sys, time
from pathlib import Path
state = Path({state!r})
words = sys.argv[1:]
if words[-1] == "--help":
    print((state / "help").read_text())
elif words == ["--version"]:
    print((state / (Path(sys.argv[0]).name + "-version")).read_text())
elif words == ["login", "status"]:
    pass
elif words == ["auth", "status"]:
    print('{{"loggedIn": true, "email": "private"}}')
elif words == ["--forward-home-settings", "false"]:
    print((state / "settings").read_text())
    sys.exit(1)
else:
    with (state / "launches").open("a") as log:
        log.write(repr(words) + chr(10))
    exec((state / "client.py").read_text())
"""


@pytest.fixture
def checkout(tmp_path, project_root, config, monkeypatch):
    monkeypatch.delenv("AGENTCTL_JOB_ID", raising=False)
    config_file = tmp_path / "agentctl.json"
    config_file.write_text(
        json.dumps(
            {
                "state_dir": str(config.state_dir),
                "project_roots": [str(project_root)],
            }
        )
    )
    monkeypatch.setenv("AGENTCTL_CONFIG", str(config_file))

    def git(*args):
        subprocess.run(
            ["git", *args], cwd=project_root, check=True, capture_output=True
        )

    git("init", "-b", "main")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "fixture",
    )
    git("remote", "add", "origin", "git@github.com:Test/project.git")
    # The fixture answers as its own GitHub remote for ls-remote.
    ssh = tmp_path / "fake-ssh"
    ssh.write_text(f"#!/bin/sh\nexec git upload-pack '{project_root}'\n")
    ssh.chmod(0o755)
    monkeypatch.setenv("GIT_SSH", str(ssh))
    monkeypatch.setenv("GIT_SSH_VARIANT", "ssh")
    commands = tmp_path / "commands"
    commands.mkdir()
    monkeypatch.setenv("PATH", str(commands) + os.pathsep + os.environ["PATH"])
    for name in ("claude", "codex"):
        binary = commands / name
        binary.write_text(CLIENT.format(python=sys.executable, state=str(tmp_path)))
        binary.chmod(0o755)
    (tmp_path / "help").write_text("--cloud")
    (tmp_path / "codex-version").write_text("codex-cli 0.180.0")
    (tmp_path / "claude-version").write_text("2.1.355 (Claude Code)")
    (tmp_path / "settings").write_text("Error: it says whether; pass --cloud")
    return project_root


@pytest.fixture
def client(checkout, tmp_path):
    """Set what the provider's client does once it is asked to submit."""

    def behave(body):
        (tmp_path / "client.py").write_text(body)

    return behave


@pytest.fixture
def launches(tmp_path):
    path = tmp_path / "launches"
    return lambda: path.read_text().splitlines() if path.exists() else []


def cloud(*argv):
    return cli.main(["cloud", *argv])


def document(capsys):
    return json.loads(capsys.readouterr().out)


def submit(capsys, provider, *argv, brief="secret task"):
    code = cloud(provider, "fixture", "--brief", brief, *argv)
    return code, document(capsys)


def until(ready, seconds=20):
    deadline = time.monotonic() + seconds
    while not (value := ready()):
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)
    return value


def test_status_and_dry_run_do_not_launch(checkout, capsys, launches, tmp_path):
    assert cloud("status", "--json") == 0
    can = {"cloud_flag": True, "follow_up": True, "signed_in": True}
    assert document(capsys) == {
        "codex": {"version": "0.180.0", **can},
        "claude": {"version": "2.1.355", **can},
    }
    assert (
        cloud("codex", "fixture", "--env", "env_1", "--brief", "private", "--dry-run")
        == 0
    )
    plan = capsys.readouterr().out
    assert "private" not in plan
    assert json.loads(plan)["repository"] == "Test/project"
    # An older client without the flag must not get the task as a local prompt.
    (tmp_path / "help").write_text("--json")
    assert cloud("status") == exits.EXIT_REFUSED
    assert "--cloud: no" in capsys.readouterr().out
    assert cloud("codex", "fixture", "--brief", "check") == exits.EXIT_REFUSED
    assert "no --cloud" in capsys.readouterr().err
    assert launches() == []


def test_claude_submits_from_its_own_terminal(
    checkout, client, capsys, config, launches
):
    client(
        """
assert all(os.isatty(fd) for fd in (0, 1, 2)), "no terminal"
os.close(os.open("/dev/tty", os.O_RDWR))
assert os.getsid(0) == os.getpid() and os.tcgetpgrp(0) == os.getpgrp()
print("\\x1b[2K\\x1b[36mCreated\\x1b[1Ccloud\\x1b[1Csession:\\x1b[0m private title")
print("View: \\x1b]8;;https://x.test\\x07"
      "https://claude.ai/code/session_01AbC?from=cli&m=0\\x1b]8;;\\x07")
print("Resume with: claude --teleport session_01AbC")
"""
    )
    assert (
        cloud("claude", str(checkout), "--env", "hosted-name", "--brief", "no")
        == exits.EXIT_REFUSED
    )
    assert launches() == []
    capsys.readouterr()
    code = cloud(
        "claude",
        str(checkout),
        *("--env", "ccpool_1", "--effort", "high"),
        *("--brief", "one $(touch leak)", "--json"),
    )
    captured = capsys.readouterr()
    row = json.loads(captured.out)
    assert code == 0, captured.err
    assert launches() == [
        repr(
            [
                "--cloud",
                "Repository Test/project. Read its project instructions.\n"
                f"one $(touch leak)\n{UNATTENDED}",
                *("--effort", "high", "--environment", "ccpool_1"),
                *("--forward-home-settings", "false"),
            ]
        )
    ]
    assert not (checkout / "leak").exists()
    assert (row["submission"], row["session_id"]) == ("submitted", "session_01AbC")
    # The client left after submission. That says nothing about the remote turn.
    assert row["turn"]["state"] == "unobserved"
    assert row["native"]["url"] == URL
    head = subprocess.check_output(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True
    ).strip()
    assert row["base"] == {
        "branch": "main",
        "commit": head,
        "remote_commit": head,
        "remote_observed": True,
    }
    assert "private title" in captured.err
    directory = config.state_dir / "cloud"
    stored = (directory / f"{row['id']}.json").read_text()
    assert "private title" not in stored and "touch leak" not in stored
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((directory / f"{row['id']}.json").stat().st_mode) == 0o600


def test_claude_sends_personal_data_only_when_this_launch_allows_it(
    client, capsys, tmp_path, monkeypatch, launches
):
    # A choice made earlier in this shell must not decide for a hosted task.
    monkeypatch.setenv("CLAUDE_CODE_ASK_BEFORE_CLOUD_UPLOAD", "0")
    client(
        CREATED + "(state / 'ask').write_text("
        "os.environ['CLAUDE_CODE_ASK_BEFORE_CLOUD_UPLOAD'])"
    )
    code, row = submit(capsys, "claude")
    assert (code, row["allowed"]) == (0, {"settings": False, "repository": False})
    assert "'--forward-home-settings', 'false'" in launches()[-1]
    assert (tmp_path / "ask").read_text() == "1"
    code, row = submit(capsys, "claude", "--send-settings", "--send-repository")
    assert (code, row["allowed"]) == (0, {"settings": True, "repository": True})
    assert "'--forward-home-settings', 'true'" in launches()[-1]
    assert (tmp_path / "ask").read_text() == "0"
    # A client that predates the option has nothing to hold back.
    (tmp_path / "settings").write_text(
        "error: unknown option '--forward-home-settings'"
    )
    assert submit(capsys, "claude")[0] == 0
    assert "forward-home" not in launches()[-1]
    before = launches()
    refused = ("claude", "fixture", "--brief", "check")
    assert cloud(*refused, "--send-settings") == exits.EXIT_REFUSED
    (tmp_path / "settings").write_text("something else")
    assert cloud(*refused) == exits.EXIT_REFUSED
    assert launches() == before


@pytest.mark.parametrize(
    "body",
    [
        "raise SystemExit(1)",
        # Another session in a title or a message is not this one.
        f"print('View: {URL}')\nprint('Created cloud session: {URL}')",
        # A name cut short by a crash would point at no session, or another one.
        f"print('Created cloud session: x')\nprint('View: {URL}', end='')",
        CREATED + "print('View: https://claude.ai/code/session_02')",
    ],
)
def test_claude_without_one_clear_session_is_uncertain_and_not_repeated(
    client, capsys, launches, body
):
    client(body)
    code, row = submit(capsys, "claude", "--key", "k")
    assert code == exits.EXIT_SUBSTRATE
    assert (row["submission"], row["session_id"]) == ("uncertain", None)
    client(CREATED)
    code, again = submit(capsys, "claude", "--key", "k")
    assert (code, again["reused"]) == (exits.EXIT_SUBSTRATE, True)
    assert again["submission"] == "uncertain"
    assert len(launches()) == 1
    # The operator decides to submit again by naming a new request.
    code, new = submit(capsys, "claude", "--key", "k2")
    assert (code, new["session_id"]) == (0, "session_01AbC")
    # A key stands for one task.
    assert (
        cloud("claude", "fixture", "--brief", "other", "--key", "k2")
        == exits.EXIT_REFUSED
    )
    assert len(launches()) == 2


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_a_last_line_without_its_end_is_shown(client, capsys, provider):
    client(
        """
print("Not started")
sys.stdout.write("Error: last words")
sys.stdout.flush()
sys.exit(3)
"""
    )
    cloud(provider, "fixture", "--brief", "check")
    captured = capsys.readouterr()
    assert json.loads(captured.out)["client"]["exit_code"] == 3
    assert "Not started\nError: last words\n" in captured.err


def test_a_process_left_on_the_terminal_does_not_hold_the_launch(client, capsys):
    client(CREATED + "subprocess.Popen(['sleep', '30'], start_new_session=True)")
    began = time.monotonic()
    code, row = submit(capsys, "claude")
    assert (code, row["client"]["exit_code"]) == (0, 0)
    assert time.monotonic() - began < 15


def test_a_claude_dialog_is_never_answered(
    client, capsys, tmp_path, monkeypatch, launches
):
    monkeypatch.setattr(cloud_client, "SUBMIT_SECONDS", 1.0)
    client(
        """
print("Upload this repository? (y/n)")
answer = sys.stdin.readline()
(state / "answered").write_text(answer)
"""
    )
    assert cloud("claude", "fixture", "--brief", "check") == exits.EXIT_SUBSTRATE
    captured = capsys.readouterr()
    row = json.loads(captured.out)
    assert (row["submission"], row["client"]["outcome"]) == ("uncertain", "timeout")
    assert "Upload this repository?" in captured.err
    assert not (tmp_path / "answered").exists()
    assert len(launches()) == 1


def test_a_claude_client_that_stays_open_is_released(client, capsys, monkeypatch):
    monkeypatch.setattr(cloud_client, "RELEASE_SECONDS", 0.2)
    monkeypatch.setattr(cloud_client, "STOP_SECONDS", 0.5)
    client(
        "import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
        + CREATED
        + "while True: print('attached', flush=True); time.sleep(0.01)"
    )
    code, row = submit(capsys, "claude")
    assert code == 0
    assert (row["submission"], row["client"]["outcome"]) == ("submitted", "released")


@pytest.mark.parametrize(
    ("body", "code", "turn"),
    [
        ('event(type="turn.completed")', 0, "completed"),
        ('event(type="turn.failed", error={"message": "no"}); sys.exit(1)', 3, None),
        ("print('Cloud stream ended', file=sys.stderr); sys.exit(1)", 3, "lost"),
        (
            'event(type="turn.failed", error={"message": "Cloud stream ended."})\n'
            "sys.exit(1)",
            3,
            "lost",
        ),
        # A clean exit without a turn event proves no result either.
        ("print('not json'); print('[]')", 3, "lost"),
        # An event is read once its line is complete.
        ("sys.stdout.write(json.dumps({'type': 'turn.completed'}))", 3, "lost"),
        # The last turn counts.
        ('event(type="turn.completed"); event(type="turn.started")', 3, "lost"),
    ],
)
def test_codex_records_the_turn_it_saw(client, capsys, launches, body, code, turn):
    client(THREAD + body)
    seen, row = submit(capsys, "codex", "--env", "env_1", "--model", "example")
    assert seen == code
    assert (row["submission"], row["session_id"]) == ("submitted", "019a-thread")
    expected = {"lost": "disconnected", None: "failed"}.get(turn, turn)
    assert row["turn"]["state"] == expected
    assert launches()[0].startswith(
        "['exec', '--cloud', '--json', '--model', 'example', '--env', 'env_1', "
    )


def test_a_thread_named_on_a_cut_line_is_not_taken(client, capsys):
    client(
        "import json\nsys.stdout.write(json.dumps("
        "{'type': 'thread.started', 'thread_id': '019a-thread'}))"
    )
    code, row = submit(capsys, "codex")
    assert code == exits.EXIT_SUBSTRATE
    assert (row["submission"], row["session_id"]) == ("uncertain", None)


def test_only_a_client_that_cannot_have_submitted_is_retried(
    checkout, client, capsys, launches, tmp_path
):
    client("print('unexpected argument', file=sys.stderr); sys.exit(2)")
    code, row = submit(capsys, "codex", "--key", "k")
    assert (code, row["submission"]) == (exits.EXIT_SUBSTRATE, "rejected")
    binary = tmp_path / "commands" / "codex"
    text = binary.read_text()
    binary.write_text("#!/nonexistent/interpreter\n")
    code, row = submit(capsys, "codex", "--key", "k")
    assert (row["submission"], row["reused"]) == ("rejected", False)
    binary.write_text(text)
    client("sys.exit(1)")
    code, row = submit(capsys, "codex", "--key", "k")
    assert (row["submission"], row["reused"]) == ("uncertain", False)
    code, row = submit(capsys, "codex", "--key", "k")
    assert (row["submission"], row["reused"]) == ("uncertain", True)
    assert len(launches()) == 2


def test_result_branch_is_checked_without_the_checkout(
    checkout, client, capsys, monkeypatch, tmp_path
):
    def ref(*argv):
        subprocess.run(
            ["git", "-C", str(checkout), "update-ref", *argv], check=True, env=None
        )

    assert (
        cloud("codex", "fixture", "--brief", "check", "--result-branch", "bad*")
        == exits.EXIT_REFUSED
    )
    assert cloud("result", "fixture", "result") == exits.EXIT_REFUSED
    capsys.readouterr()
    client(THREAD + "sys.exit(1)")
    code, row = submit(capsys, "codex", "--result-branch", "result")
    assert code == exits.EXIT_SUBSTRATE
    assert row["result_before"] is None
    assert row["delivery"]["changed"] is False
    ref("refs/heads/result", "HEAD")
    assert cloud("result", "fixture", "result", "--json") == 0
    head = document(capsys)["head"]
    # The worktree a task was sent from is often gone by the time it delivers.
    moved = tmp_path / "remote-only"
    checkout.rename(moved)
    ssh = tmp_path / "fake-ssh"
    ssh.write_text(ssh.read_text().replace(str(checkout), str(moved)))
    checkout = moved
    assert cloud("show", "019a-thread", "--json") == 0
    assert document(capsys)["delivery"]["head"] is None
    assert cloud("check", row["id"], "--json") == 0
    seen = document(capsys)
    assert seen["live"]["result_branch"]["head"] == head
    assert seen["live"]["session"] == "not observed"
    # A push is a delivery, not the end of the remote turn.
    assert seen["recorded"]["turn"]["state"] == "disconnected"
    ref("-d", "refs/heads/result")
    assert cloud("check", row["id"]) == 0
    assert "changed, then deleted" in capsys.readouterr().out
    assert cloud("show", row["id"], "--json") == 0
    assert document(capsys)["delivered"]["head"] == head


def test_receipts_are_found_by_id_session_url_and_job(client, capsys, monkeypatch):
    client(CREATED)
    monkeypatch.setenv("AGENTCTL_JOB_ID", "cloud-job")
    _, claude = submit(capsys, "claude")
    client(THREAD + 'event(type="turn.completed")')
    monkeypatch.delenv("AGENTCTL_JOB_ID")
    _, codex = submit(capsys, "codex")
    for selector in (claude["id"], "session_01AbC", URL + "?from=cli", "cloud-job"):
        assert cloud("show", selector, "--json") == 0
        assert document(capsys)["id"] == claude["id"]
    assert cloud("list", "--json") == 0
    assert {row["id"] for row in document(capsys)["receipts"]} == {
        claude["id"],
        codex["id"],
    }
    assert cloud("list", "--provider", "codex") == 0
    text = capsys.readouterr().out
    assert codex["session_id"] in text and claude["session_id"] not in text
    assert cloud("list", "--repository", "test/other", "--json") == 0
    assert document(capsys)["receipts"] == []
    assert cloud("show", "session_unknown") == exits.EXIT_REFUSED


def test_observe_delegates_one_read_and_keeps_nothing(
    checkout, capsys, monkeypatch, launches, config
):
    thread = "01900000-0000-7000-8000-000000000001"
    calls, state = [], "idle"

    def read(provider, session_id, *, cwd, timeout):
        calls.append((provider, session_id, str(cwd), timeout))
        if state == "broken":
            raise OSError("no terminal")
        return {"session_id": session_id, "state": state}

    monkeypatch.setattr(cloud_observe, "observe", read)
    assert cloud("observe", "codex", thread, "--json") == 0
    assert document(capsys) == {"session_id": thread, "state": "idle"}
    assert cloud("observe", "claude", URL + "?from=cli") == 0
    assert calls == [
        ("codex", thread, os.getcwd(), 40),
        ("claude", "session_01AbC", os.getcwd(), 40),
    ]
    state = "unavailable"
    assert cloud("observe", "codex", thread) == exits.EXIT_REFUSED
    state = "broken"
    assert cloud("observe", "codex", thread) == exits.EXIT_REFUSED
    assert "not observed" in capsys.readouterr().err
    # A name could select another thread.
    assert cloud("observe", "codex", "latest") == exits.EXIT_REFUSED
    assert len(calls) == 4
    assert launches() == [] and not (config.state_dir / "cloud").exists()


def test_an_adopted_session_is_not_presented_as_a_launch(
    checkout, client, capsys, launches
):
    thread = "01900000-0000-7000-8000-000000000001"
    adopt = ("adopt", "codex", thread, "fixture", "--result-branch", "main")
    assert cloud(*adopt) == 0
    row = document(capsys)
    assert (row["kind"], row["submission"]) == ("adopted", "external")
    assert row["turn"]["state"] == "unobserved"
    assert [
        row[name] for name in ("base", "request", "submitted_at", "job_id", "launcher")
    ] == [None] * 5
    assert row["client"]["outcome"] is None
    # The branch counts from its tip at adoption, not from an invented launch.
    assert cloud("check", thread, "--json") == 0
    seen = document(capsys)
    assert seen["live"]["result_branch"]["changed"] is False
    assert seen["recorded"]["submission"] == "external"
    assert cloud("show", thread) == 0
    assert "client" not in capsys.readouterr().out
    assert cloud(*adopt) == 0
    assert document(capsys)["reused"] is True
    assert cloud(*adopt[:-1], "other") == exits.EXIT_REFUSED
    assert cloud("adopt", "codex", "name", "fixture") == exits.EXIT_REFUSED
    assert launches() == []
    # AgentCTL's own submission stays one.
    client(CREATED)
    capsys.readouterr()
    _, own = submit(capsys, "claude")
    assert cloud("adopt", "claude", URL, "fixture") == 0
    again = document(capsys)
    assert (again["id"], again["kind"]) == (own["id"], "submission")
    assert cloud("list", "--json") == 0
    assert len(document(capsys)["receipts"]) == 2


def commit(checkout, name):
    """Point a branch at a commit of its own and return the commit."""
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.com")

    def git(*argv):
        return subprocess.check_output(
            ["git", "-C", str(checkout), *identity, *argv], text=True
        ).strip()

    made = git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", name)
    git("update-ref", f"refs/heads/{BRANCH}", made)
    return made


BRANCH = "claude/named-later"
TRACKING = {
    *("result_branch", "result_before", "result_source", "result_tracked_at"),
    *("updated_at", "revision"),
}


def stored(row):
    """What the receipt itself holds, without what a reader adds to it."""
    added = ("reused", "follow_ups", "evidence", "attention", "mark", "log")
    return {name: value for name, value in row.items() if name not in added}


def test_track_attaches_a_branch_named_after_the_submission(
    checkout, client, capsys, launches
):
    client(CREATED)
    _, first = submit(capsys, "claude", "--key", "k")
    head = commit(checkout, "one")
    assert cloud("track", URL, BRANCH, "--head", head) == 0
    row = document(capsys)
    assert (row["result_branch"], row["result_before"]) == (BRANCH, head)
    assert row["result_tracked_at"] and row["reused"] is False
    # What the launch recorded is not touched.
    assert {k: v for k, v in stored(row).items() if k not in TRACKING} == {
        k: v for k, v in stored(first).items() if k not in TRACKING
    }
    assert row["result_source"] == "operator"
    assert cloud("check", first["id"], "--json") == 0
    assert document(capsys)["live"]["result_branch"]["changed"] is False
    later = commit(checkout, "two")
    assert cloud("check", first["id"], "--json") == 0
    assert document(capsys)["recorded"]["delivered"]["head"] == later
    # A repeat keeps the first starting point although the branch moved on.
    for again in ((), ("--head", head)):
        assert cloud("track", first["id"], BRANCH, *again) == 0
        repeat = document(capsys)
        assert (repeat["reused"], repeat["result_before"]) == (True, head)
    for other in ((BRANCH, "--head", later), ("main", "--head", head), ("main",)):
        assert cloud("track", first["id"], *other) == exits.EXIT_REFUSED
    capsys.readouterr()
    # The request is still the one that was submitted without a branch.
    code, replay = submit(capsys, "claude", "--key", "k")
    assert (code, replay["reused"], replay["result_branch"]) == (0, True, BRANCH)
    assert len(launches()) == 1


def test_track_refuses_what_it_cannot_confirm(
    checkout, client, capsys, monkeypatch, launches
):
    client(CREATED)
    _, row = submit(capsys, "claude")
    head = commit(checkout, "one")
    main = subprocess.check_output(
        ["git", "-C", str(checkout), "rev-parse", "main"], text=True
    ).strip()

    def refused(*argv):
        assert cloud("track", *argv) == exits.EXIT_REFUSED
        return capsys.readouterr().err

    assert "--head" in refused(row["id"], BRANCH)
    assert "--head" in refused(row["id"], BRANCH, "--head", head[:12])
    assert "--head" in refused(row["id"], BRANCH, "--head", "")
    assert "nothing was attached" in refused(row["id"], BRANCH, "--head", main)
    assert "absent" in refused(row["id"], "missing", "--head", head)
    for name in ("", "bad*", "a..b", f"refs/heads/{BRANCH}"):
        refused(row["id"], name, "--head", head)
    refused("session_unknown", BRANCH, "--head", head)

    # The branch moves, or another operator binds, while this one takes the lock.
    lock, moved = cloud_receipts.exclusive, []

    def before_lock(change):
        def raced(config, receipt):
            monkeypatch.setattr(cloud_receipts, "exclusive", lock)
            change()
            return lock(config, receipt)

        monkeypatch.setattr(cloud_receipts, "exclusive", raced)

    before_lock(lambda: moved.append(commit(checkout, "two")))
    assert "nothing was attached" in refused(row["id"], BRANCH, "--head", head)
    assert cloud("show", row["id"], "--json") == 0
    assert stored(document(capsys)) == stored(row)
    before_lock(lambda: cloud("track", row["id"], "main", "--head", main))
    assert "already tracks main" in refused(row["id"], BRANCH, "--head", moved[0])
    assert cloud("show", row["id"], "--json") == 0
    assert document(capsys)["result_branch"] == "main"

    # A submission that named no session has nothing a branch could belong to.
    client("sys.exit(1)")
    _, lost = submit(capsys, "claude")
    assert "names no session" in refused(lost["id"], BRANCH, "--head", moved[0])
    assert len(launches()) == 2


def test_track_waits_for_the_launcher_to_end(checkout, client, capsys):
    client(STREAMING + "time.sleep(60)")
    head = commit(checkout, "one")
    launcher = start("codex", "fixture")
    until(lambda: next((r for r in recorded(capsys) if r["session_id"]), None))
    argv = ("track", "019a-thread", BRANCH, "--head", head)
    assert cloud(*argv) == exits.EXIT_REFUSED
    assert "running launcher" in capsys.readouterr().err
    launcher.send_signal(signal.SIGTERM)
    ended = json.loads(launcher.communicate(timeout=30)[0])
    assert ended["result_branch"] is None
    assert cloud(*argv) == 0
    row = document(capsys)
    assert row["result_branch"] == BRANCH
    assert (row["turn"], row["client"]) == (ended["turn"], ended["client"])


def test_a_retried_job_does_not_submit_twice(client, capsys, monkeypatch, launches):
    client(CREATED)
    monkeypatch.setenv("AGENTCTL_JOB_ID", "job-1")
    _, first = submit(capsys, "claude")
    code, retry = submit(capsys, "claude")
    assert (code, retry["id"], retry["reused"]) == (0, first["id"], True)
    # Another task of the same job, and the same task in another job, are new.
    assert submit(capsys, "claude", brief="other")[1]["reused"] is False
    monkeypatch.setenv("AGENTCTL_JOB_ID", "job-2")
    assert submit(capsys, "claude")[1]["reused"] is False
    assert len(launches()) == 3


def test_an_unreadable_receipt_blocks_the_submission(client, capsys, config, launches):
    client(CREATED)
    _, row = submit(capsys, "claude", "--key", "k")
    (config.state_dir / "cloud" / f"{row['id']}.json").write_text("{")
    assert (
        cloud("claude", "fixture", "--brief", "secret task", "--key", "k")
        == exits.EXIT_REFUSED
    )
    assert cloud("list", "--json") == exits.EXIT_REFUSED
    assert len(json.loads(capsys.readouterr().out)["unreadable"]) == 1
    assert len(launches()) == 1


def test_a_full_disk_stops_a_submission_but_not_a_running_client(
    client, capsys, monkeypatch, launches
):
    client(CREATED)
    save, calls = cloud_receipts.save, []

    def limited(config, record):
        calls.append(record)
        if len(calls) != working:
            raise OSError(28, "No space left on device")
        save(config, record)

    monkeypatch.setattr(cloud_receipts, "save", limited)
    working = 0
    assert cloud("claude", "fixture", "--brief", "check") == exits.EXIT_REFUSED
    assert launches() == []
    capsys.readouterr()
    calls, working = [], 1
    assert cloud("claude", "fixture", "--brief", "check") == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["session_id"] == "session_01AbC"
    assert "Receipt not saved" in captured.err and "session_01AbC" in captured.err


def start(*argv):
    return subprocess.Popen(
        [sys.executable, "-m", "agentctl.cli", "cloud", *argv, "--brief", "check"],
        env=child_environment(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        text=True,
    )


STREAMING = THREAD + '(state / "client-pid").write_text(str(os.getpid()))\n'


def recorded(capsys):
    assert cloud("list", "--json") == 0
    return document(capsys)["receipts"]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize("whole_unit", [False, True])
def test_a_stop_ends_the_client_and_keeps_the_session(
    client, capsys, tmp_path, whole_unit
):
    client(STREAMING + "time.sleep(60)")
    launcher = start("codex", "fixture", "--key", "k", "--result-branch", "result")
    row = until(lambda: next((r for r in recorded(capsys) if r["session_id"]), None))
    assert (row["launcher"], row["client"]["outcome"]) == ("running", None)
    # The same request joins the running one.
    code, joined = submit(
        capsys, "codex", "--key", "k", "--result-branch", "result", brief="check"
    )
    assert (code, joined["reused"], joined["launcher"]) == (0, True, "running")
    launcher.send_signal(signal.SIGTERM)
    if whole_unit:
        os.kill(int((tmp_path / "client-pid").read_text()), signal.SIGTERM)
    out, _ = launcher.communicate(timeout=30)
    assert launcher.returncode == exits.EXIT_SUBSTRATE
    row = json.loads(out)
    assert row["client"]["outcome"] == "cancelled"
    assert (row["submission"], row["turn"]["state"]) == ("submitted", "disconnected")
    assert not alive(int((tmp_path / "client-pid").read_text()))


def test_a_killed_launcher_leaves_a_receipt_that_stops_a_repeat(
    client, capsys, tmp_path, launches
):
    client("(state / 'client-pid').write_text(str(os.getpid()))\ntime.sleep(60)")
    launcher = start("codex", "fixture", "--key", "k")
    pid = int(until(lambda: _read(tmp_path / "client-pid")))
    launcher.kill()
    launcher.communicate(timeout=30)
    os.kill(pid, signal.SIGKILL)
    (row,) = recorded(capsys)
    assert (row["submission"], row["client"]["outcome"]) == ("uncertain", "lost")
    code, again = submit(capsys, "codex", "--key", "k", brief="check")
    assert (code, again["reused"]) == (exits.EXIT_SUBSTRATE, True)
    assert again["submission"] == "uncertain"
    assert len(launches()) == 1


def _read(path):
    return path.read_text() if path.exists() else ""


def test_concurrent_identical_requests_submit_once(client, launches):
    client("time.sleep(3)\n" + CREATED)
    running = [start("claude", "fixture", "--key", "k") for _ in range(4)]
    rows = [json.loads(one.communicate(timeout=60)[0]) for one in running]
    assert [one.returncode for one in running] == [0] * 4
    assert len({row["id"] for row in rows}) == 1
    assert sorted(row["reused"] for row in rows) == [False, True, True, True]
    assert len(launches()) == 1


def test_local_only_origin_never_triggers_a_bundle(checkout, launches):
    subprocess.run(
        ["git", "-C", str(checkout), "remote", "set-url", "origin", "../private"],
        check=True,
    )
    assert cloud("claude", "fixture", "--brief", "check") == exits.EXIT_REFUSED
    assert launches() == []
