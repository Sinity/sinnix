from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agentctl import artifacts, cli, pueue
from agentctl import run as run_module
from agentctl.config import Config
from agentctl.run import (
    CANCELLED_EXIT_CODE,
    MAX_LOG_BYTES,
    OUT_OF_MEMORY_EXIT_CODE,
    REFUSED_EXIT_CODE,
    TIMEOUT_EXIT_CODE,
    VANISHED_EXIT_CODE,
    cancel_marker_for,
    main,
    outcome_path_for,
    unit_description,
    unit_for,
)
from conftest import FakePueue, child_environment


@pytest.fixture(autouse=True)
def phone_notifications(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "sinnix_lib.notify.notify_phone", lambda *a, **kw: calls.append((a, kw))
    )
    return calls


# The pools a host declares; each has its own slice.
DECLARED_POOLS = (
    "disposable",
    "normal",
    "bulk",
    "compile",
    "background",
    "measure",
    "system-build",
    "codex",
    "service",
)


@pytest.fixture(autouse=True)
def declared_pools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A host configuration declaring the pools, never the host's own."""
    location = tmp_path / "agentctl-pools.json"
    location.write_text(
        json.dumps(
            {
                "event_spool": str(tmp_path / "events.jsonl"),
                "test_tmpfs": {"fixture": ["gate_check"], "test_project": ["focused"]},
                "pools": {
                    pool: {
                        "parallel": 1,
                        "disposable": pool != "measure",
                        "measurement": {
                            "measure": "exclusive",
                            "service": "independent",
                        }.get(pool, "yields"),
                    }
                    for pool in DECLARED_POOLS
                },
            }
        )
    )
    monkeypatch.setenv("AGENTCTL_CONFIG", str(location))


def user_manager() -> None:
    """Skip unless this test can start a real transient service."""
    if not Path(f"/run/user/{os.getuid()}/bus").exists():
        pytest.skip("no user systemd bus is available")


def test_supervisor_import_rss_stays_small() -> None:
    # A queued job keeps this interpreter resident until its unit exits.
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import agentctl.run; "
            "print(open('/proc/self/status').read().split('VmRSS:')[1].splitlines()[0].split()[0])",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert int(child.stdout.strip()) < 50_000


def write_launch(tmp_path: Path, name: str = "launch.json", **overrides: Any) -> Path:
    launch: dict[str, Any] = {
        "job_id": "job-a",
        "project_id": "fixture",
        "operation": "check",
        "argv": ["true"],
        "environment": {"PATH": os.environ["PATH"]},
        "working_directory": str(tmp_path),
        "timeout_seconds": 30,
        "result_kind": "exit",
        "label": "fixture:check:job-a",
        "log_path": str(tmp_path / "job-a.log"),
        "event_spool_path": str(tmp_path / "events.jsonl"),
        "scratch": {"kind": "nvme", "path": str(tmp_path / "nvme" / "job-a")},
    }
    launch.update(overrides)
    path = tmp_path / name
    path.write_text(json.dumps(launch))
    return path


def events(tmp_path: Path) -> list[dict[str, Any]]:
    spool = tmp_path / "events.jsonl"
    if not spool.exists():
        return []
    return [json.loads(line) for line in spool.read_text().splitlines()]


def log_of(tmp_path: Path) -> str:
    return (tmp_path / "job-a.log").read_text()


def outcome_of(tmp_path: Path) -> dict[str, Any]:
    return json.loads(outcome_path_for(tmp_path / "job-a.log").read_text())


def test_git_observation_is_read_only_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def probe(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        assert kwargs["env"]["GIT_OPTIONAL_LOCKS"] == "0"
        output = {
            "rev-parse": "head\n" if command[-1] == "HEAD" else "tree\n",
            "status": " M changed.py\n",
        }[command[3]]
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    monkeypatch.setattr(run_module.subprocess, "run", probe)

    monkeypatch.setattr(run_module, "content_tree", lambda _path: "worktree-tree")
    observed = run_module.git_observation(tmp_path, observed_at="2026-09-11T00:00:00Z")

    assert observed == {
        "observed_at": "2026-09-11T00:00:00Z",
        "content_tree": "worktree-tree",
        "head": "head",
        "tree": "tree",
        "dirty": True,
        "status": "observed",
        "reason": None,
    }
    assert [command[3:] for command in calls] == [
        ["rev-parse", "HEAD"],
        ["rev-parse", "HEAD^{tree}"],
        ["status", "--porcelain=v1", "--untracked-files=all"],
    ]


def test_execution_receipt_distinguishes_changed_and_unavailable_endpoints() -> None:
    start = {
        "observed_at": "start",
        "head": "a",
        "tree": "b",
        "dirty": False,
        "status": "observed",
        "reason": None,
    }
    changed = {**start, "observed_at": "end", "tree": "c"}

    assert run_module.execution_receipt(start, changed)["binding"] == "changed"
    unavailable = {**changed, "status": "unavailable", "reason": "git_tree_unavailable"}
    receipt = run_module.execution_receipt(start, unavailable)
    assert receipt["binding"] == "unavailable"
    assert receipt["reason"] == "git_observation_unavailable"


def test_cached_command_records_checkout_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = write_launch(
        tmp_path, argv=["true"], tree_receipt={}, environment_receipt={}
    )
    observations = iter(
        [
            {
                "observed_at": "start",
                "head": "a",
                "tree": "b",
                "dirty": False,
                "status": "observed",
                "reason": None,
            },
            {
                "observed_at": "end",
                "head": "a",
                "tree": "b",
                "dirty": False,
                "status": "observed",
                "reason": None,
            },
        ]
    )
    monkeypatch.setattr(
        run_module, "git_observation", lambda *_args: next(observations)
    )

    assert main([str(launch)]) == 0
    outcome = outcome_of(tmp_path)
    assert outcome["attempt"] == 1
    receipt = outcome["execution_receipt"]
    assert receipt["binding"] == "unchanged_endpoints"
    assert receipt["start"]["head"] == "a"
    reference = events(tmp_path)[-1]["outcome_ref"]
    assert (
        json.loads(Path(reference["path"]).read_text())["execution_receipt"] == receipt
    )
    assert (
        reference["sha256"]
        == hashlib.sha256(Path(reference["path"]).read_bytes()).hexdigest()
    )


@pytest.mark.parametrize("follow", [False, True])
def test_large_checkout_record_reaches_tail_and_follow(
    tmp_path: Path,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    follow: bool,
) -> None:
    # Exercise the real producer and reader, not a fabricated compact event:
    # an outcome too large for one event line travels as an outcome_ref.
    inventory = {
        f"file-{i}.py": {"sha256": "a" * 64, "bytes": i} for i in range(15_000)
    }
    observation = {
        "status": "observed",
        "head": "a",
        "tree": "b",
        "dirty": False,
        "padding": inventory,
    }
    monkeypatch.setattr(run_module, "git_observation", lambda *_args: observation)
    launch = write_launch(tmp_path, tree_receipt={}, environment_receipt={})
    config.event_spool.touch()

    def produce() -> None:
        assert main([str(launch)]) == 0

    sleeps = 0

    def on_idle(_seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 1:
            produce()
        else:
            raise KeyboardInterrupt

    if follow:
        # Replace only the CLI's clock reference, not subprocess's time.sleep.
        monkeypatch.setattr(cli, "time", SimpleNamespace(sleep=on_idle))
    else:
        produce()
    arguments = argparse.Namespace(
        events_verb="tail", project="fixture", follow=follow, lines=0 if follow else 40
    )
    assert cli._events(arguments, config, cli.Output(as_json=True)) == 0
    observed = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [event["phase"] for event in observed] == ["started", "finished"]
    terminal = observed[-1]
    assert {
        key: terminal[key]
        for key in ("job_id", "attempt", "project", "operation", "outcome", "exit_code")
    } == {
        "job_id": "job-a",
        "attempt": 1,
        "project": "fixture",
        "operation": "check",
        "outcome": "success",
        "exit_code": 0,
    }
    reference = terminal["outcome_ref"]
    path = Path(reference["path"])
    assert path == tmp_path / "job-a.attempts/1/output.outcome"
    payload = path.read_bytes()
    assert len(payload) > cli.MAX_EVENT_LINE_BYTES
    assert reference["sha256"] == hashlib.sha256(payload).hexdigest()
    receipt = json.loads(payload)["execution_receipt"]
    assert receipt["start"] == receipt["end"] == observation
    assert (
        max(len(line) for line in config.event_spool.read_bytes().splitlines()) < 4096
    )
    assert "execution_receipt" not in terminal and "execution_evidence" not in terminal


def described(pool: str, task: object) -> str:
    return unit_description(pueue.daemon_tag(), pool, str(task))


@dataclass
class FakeSystemd:
    """`systemd-run` and `systemctl` on PATH, driven by files the test writes.

    The runner exports every `--setenv`, honours the stdout/stderr properties
    and execs the command; `systemctl show` prints `show.out`, `list-units`
    prints `units.out`, and every call lands in the ledger.
    """

    root: Path

    @property
    def show(self) -> Path:
        return self.root / "show.out"

    @property
    def units(self) -> Path:
        return self.root / "units.out"

    def run_argv(self) -> list[str]:
        recorder = self.root / "systemd-run-argv"
        return recorder.read_text().splitlines() if recorder.exists() else []

    def systemctl_calls(self) -> list[list[str]]:
        ledger = self.root / "systemctl-calls"
        if not ledger.exists():
            return []
        return [line.split() for line in ledger.read_text().splitlines()]

    def active(self, *units: tuple[str, str | None]) -> None:
        """Units `list-units` reports running, each with its Description."""
        self.units.write_text(
            "".join(
                f"{unit} loaded active running {description or ''}\n"
                for unit, description in units
            )
        )

    def terminal(self, **properties: str) -> None:
        # A command that exited 0 leaves its RemainAfterExit unit active
        # (exited) until the wrapper stops it.
        shown = {
            "LoadState": "loaded",
            "ControlGroup": "",
            "ActiveState": "active",
            "SubState": "exited",
            "Result": "success",
            "ExecMainStatus": "0",
            "ExecMainCode": "exited",
            **properties,
        }
        self.show.write_text("".join(f"{k}={v}\n" for k, v in shown.items()))


@pytest.fixture
def fake_systemd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeSystemd:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    fake = FakeSystemd(tmp_path)
    fake.terminal()
    fake.units.write_text("")
    runner = fake_bin / "systemd-run"
    runner.write_text(
        "#!/bin/sh\n"
        # A managed unit receives the supplied provenance, not the test
        # runner's outer AgentCTL job identity.
        "unset AGENTCTL_JOB_ID AGENTCTL_CORRELATION_ID AGENTCTL_PROJECT_ID "
        "AGENTCTL_OPERATION AGENTCTL_CHECKOUT_ID AGENTCTL_CHECKOUT_HEAD "
        "DEVKIT_JOB_RUNNER DEVKIT_JOB_ID DEVKIT_SCRATCH\n"
        f"printf '%s\\n' \"$@\" > {tmp_path / 'systemd-run-argv'}\n"
        "out=/dev/stdout; err=/dev/stderr\n"
        'while [ "$1" != "--" ]; do\n'
        '  case "$1" in\n'
        '    --setenv=*) export "${1#--setenv=}" ;;\n'
        '    -p) shift; case "$1" in\n'
        '      StandardOutput=*) out="${1#*:}" ;;\n'
        '      StandardError=*) err="${1#*:}" ;;\n'
        "    esac ;;\n"
        "  esac\n"
        "  shift\n"
        "done\n"
        "shift\n"
        'exec "$@" >>"$out" 2>>"$err"\n'
    )
    runner.chmod(0o755)
    systemctl = fake_bin / "systemctl"
    systemctl.write_text(
        "#!/bin/sh\n"
        f"printf 'systemctl %s\\n' \"$*\" >> {tmp_path / 'systemctl-calls'}\n"
        'case "$*" in\n'
        "  *show*ControlGroup*.slice) echo ControlGroup=/fixture.slice ;;\n"
        f"  *show*) cat {fake.show} ;;\n"
        f"  *list-units*) cat {fake.units} ;;\n"
        "esac\n"
    )
    systemctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    return fake


def test_a_successful_command_spools_its_start_and_finish(
    tmp_path: Path, phone_notifications
) -> None:
    launch = write_launch(tmp_path, argv=["sh", "-c", "echo out; echo err >&2"])

    assert main([str(launch)]) == 0

    assert "out" in log_of(tmp_path) and "err" in log_of(tmp_path)
    spooled = events(tmp_path)
    assert [event["phase"] for event in spooled] == ["started", "finished"]
    # The callback spools `queue-task` finish events; the start must carry the
    # same kind or a lane's timeline shows only its endings.
    assert {event["kind"] for event in spooled} == {"queue-task"}
    assert spooled[0]["job_id"] == "job-a"
    assert spooled[1]["outcome"] == "success"
    assert phone_notifications == []
    assert outcome_of(tmp_path)["outcome"] == "success"
    outcome = outcome_path_for(tmp_path / "job-a.log")
    assert outcome.stat().st_mode & 0o777 == 0o600
    assert not list(outcome.parent.glob(f".{outcome.name}.atomic-tmp-*"))


@pytest.mark.parametrize(
    ("outcome", "exit_code"),
    [
        ("success", 0),
        ("failed", 3),
        ("timeout", TIMEOUT_EXIT_CODE),
        ("cancelled", CANCELLED_EXIT_CODE),
        ("vanished", VANISHED_EXIT_CODE),
        ("refused", REFUSED_EXIT_CODE),
        ("out-of-memory", OUT_OF_MEMORY_EXIT_CODE),
    ],
)
def test_terminal_outcomes_publish_records_without_phone_interruptions(
    tmp_path: Path,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
    phone_notifications,
    outcome: str,
    exit_code: int,
) -> None:
    overrides: dict[str, Any] = {"pool": "normal"}
    if outcome == "failed":
        fake_systemd.terminal(Result="exit-code", ExecMainStatus=str(exit_code))
        overrides["argv"] = ["sh", "-c", "exit 3"]
    elif outcome == "timeout":
        fake_systemd.terminal(Result="timeout")
    elif outcome == "out-of-memory":
        fake_systemd.terminal(
            Result="oom-kill", ExecMainCode="killed", ExecMainStatus="9"
        )
    elif outcome == "cancelled":
        marker = cancel_marker_for(tmp_path / "job-a.log")
        marker.write_text(json.dumps({"attempt": 1}))
        overrides["argv"] = ["touch", str(marker)]
    elif outcome == "vanished":
        fake_systemd.show.write_text("LoadState=not-found\nResult=success\n")
        overrides["argv"] = ["sh", "-c", "exit 3"]
    elif outcome == "refused":
        overrides["argv"] = [str(tmp_path / "absent-command")]
    launch = write_launch(tmp_path, **overrides)
    assert main([str(launch)]) == exit_code

    record = outcome_of(tmp_path)
    assert record["outcome"] == outcome
    assert record["exit_code"] == exit_code
    finished = events(tmp_path)[-1]
    assert finished["phase"] == "finished"
    assert finished["outcome"] == outcome
    assert finished["exit_code"] == exit_code
    reference = finished["outcome_ref"]
    retained = Path(reference["path"])
    assert hashlib.sha256(retained.read_bytes()).hexdigest() == reference["sha256"]
    assert retained.stat().st_mode & 0o777 == 0o600
    assert phone_notifications == []


@pytest.mark.parametrize(
    ("code", "status", "exit_code"),
    [("exited", "0", 1), ("killed", "15", 128 + 15)],
)
def test_a_unit_stopped_from_outside_is_a_failure_with_its_reason(
    tmp_path: Path,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
    code: str,
    status: str,
    exit_code: int,
) -> None:
    # `systemctl stop` from outside leaves the unit inactive with a clean
    # result: SIGTERM counts as clean, and the command may exit 0 on it.
    fake_systemd.terminal(
        ActiveState="inactive",
        SubState="dead",
        ExecMainCode=code,
        ExecMainStatus=status,
    )
    launch = write_launch(tmp_path, pool="normal")

    assert main([str(launch)]) == exit_code

    record = outcome_of(tmp_path)
    assert record["outcome"] == "failed"
    assert record["reason"] == "stopped from outside the job"
    assert "was stopped from outside the job" in log_of(tmp_path)
    assert events(tmp_path)[-1]["outcome"] == "failed"


def test_event_append_failure_preserves_the_completed_owner_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_append(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("synthetic spool unavailable")

    monkeypatch.setattr(run_module, "append_jsonl", fail_append)
    launch = write_launch(tmp_path)

    assert main([str(launch)]) == 0
    assert outcome_of(tmp_path)["outcome"] == "success"
    assert outcome_of(tmp_path)["exit_code"] == 0
    assert events(tmp_path) == []


def test_worker_exports_queue_identity_to_the_child(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    launch = write_launch(
        tmp_path,
        argv=[
            "sh",
            "-c",
            'printf \'%s %s %s %s %s %s\' "$AGENTCTL_JOB_ID" "$AGENTCTL_PROJECT_ID" "$AGENTCTL_OPERATION" "$DEVKIT_JOB_RUNNER" "$DEVKIT_JOB_ID" "${DEVKIT_SCRATCH-unset}"',
        ],
        pool="normal",
        environment={
            "PATH": os.environ["PATH"],
            "DEVKIT_JOB_RUNNER": "parent",
            "DEVKIT_JOB_ID": "parent-job",
            "DEVKIT_SCRATCH": "/parent/scratch",
        },
    )

    assert main([str(launch)]) == 0
    assert log_of(tmp_path) == (
        f"job-a fixture check agentctl job-a {tmp_path / 'nvme' / 'job-a'}"
    )


def test_a_declared_pool_runs_the_child_as_a_service(
    tmp_path: Path,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
) -> None:
    """The unit is recoverable from pueue; the job ends with its command, and
    the wrapper's stop of the unit ends whatever the command left behind."""
    launch = write_launch(
        tmp_path,
        pool="normal",
        argv=["sh", "-c", 'printf "%s" "$AGENTCTL_QUEUE_WORKER"'],
    )
    assert main([str(launch)]) == 0

    argv = fake_systemd.run_argv()
    unit = unit_for(launch, "normal")
    assert unit.endswith(".service")
    assert f"--unit={unit}" in argv
    assert "--slice=agent-ctl-normal.slice" in argv
    assert "--expand-environment=no" in argv
    assert "--collect" not in argv
    for setting in (
        "ExitType=main",
        "KillMode=control-group",
        "RemainAfterExit=yes",
        "IOAccounting=yes",
        "RuntimeMaxSec=30",
        f"StandardOutput=append:{(tmp_path / 'job-a.log').resolve()}",
        f"StandardError=append:{(tmp_path / 'job-a.log').resolve()}",
    ):
        assert argv[argv.index(setting) - 1] == "-p"
    assert log_of(tmp_path) == "1"
    assert ["systemctl", "--user", "stop", unit] in fake_systemd.systemctl_calls()
    assert [
        "systemctl",
        "--user",
        "reset-failed",
        unit,
    ] in fake_systemd.systemctl_calls()


def test_a_launch_input_without_a_pool_is_contained_by_its_pueue_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
) -> None:
    """A repository queueing the wrapper itself still gets a cgroup."""
    monkeypatch.setenv("PUEUE_GROUP", "normal")
    launch = write_launch(tmp_path)
    assert "pool" not in json.loads(launch.read_text())

    assert main([str(launch)]) == 0

    assert f"--unit={unit_for(launch, 'normal')}" in fake_systemd.run_argv()


def test_the_start_event_records_the_group_the_task_actually_ran_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
) -> None:
    monkeypatch.setenv("PUEUE_GROUP", "bulk")
    launch = write_launch(tmp_path, pool="normal")

    assert main([str(launch)]) == 0

    assert [event["pool"] for event in events(tmp_path)] == ["bulk", "bulk"]
    assert "--slice=agent-ctl-bulk.slice" in fake_systemd.run_argv()


def test_units_stay_distinct_when_their_launch_inputs_share_a_name() -> None:
    """Two checkouts name their launch inputs alike; one cancel must not reach both."""
    stem = "normal-slot-4242"
    long_stem = "x" * 400
    units = {
        unit_for(
            f"/mnt/nvme-1tb/development/worktree/{name}/.cache/verify/{stem}.json",
            "normal",
        )
        for name in ("checkout-a", "checkout-b")
    } | {
        unit_for(f"/inputs/{long_stem}{suffix}.json", "normal")
        for suffix in ("-one", "-two")
    }

    assert len(units) == 4
    assert all(unit.startswith("agentctl-normal-") for unit in units)
    assert all(len(unit) < 256 for unit in units)


@pytest.mark.parametrize(
    ("settings", "swapless"),
    [
        ([], False),
        (["MemoryHigh=1G"], False),
        (["MemoryMax=infinity"], False),
        (["MemorySwapMax=0"], True),
        (["MemoryMax=1G"], True),
    ],
)
def test_only_capped_jobs_or_explicit_requests_exclude_swap(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue, settings, swapless
) -> None:
    launch = write_launch(tmp_path, pool="compile", unit_properties=settings)
    assert main([str(launch)]) == 0
    argv = fake_systemd.run_argv()
    assert argv[: argv.index("--")].count("MemorySwapMax=0") == int(swapless)


def test_unit_properties_bound_the_task_unit_itself(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    launch = write_launch(
        tmp_path,
        pool="codex",
        unit_properties=[
            "MemoryMax=10G",
            "CPUWeight=50",
            "IOReadBandwidthMax=/realm 20M",
            # Stored before swap requests were refused; the job still gets none.
            "MemorySwapMax=infinity",
        ],
    )

    assert main([str(launch)]) == 0

    argv = fake_systemd.run_argv()
    for setting in ("MemoryMax=10G", "CPUWeight=50", "IOReadBandwidthMax=/realm 20M"):
        assert argv[argv.index(setting) - 1] == "-p"
        assert argv.index(setting) < argv.index("--")
    swap = [a for a in argv[: argv.index("--")] if a.startswith("MemorySwapMax=")]
    assert swap == ["MemorySwapMax=0"]


def test_job_start_and_retry_apply_invocation_limits_to_the_command_unit(
    project_root: Path,
    config: Config,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    descriptor = project_root / ".agentctl/project.toml"
    descriptor.write_text(
        descriptor.read_text().replace(
            'exec = ["true"]',
            'exec = ["printf", "%s"]\nunit_properties = '
            '["MemoryMax=3G", "ReadOnlyPaths=/fixture"]',
        )
    )
    monkeypatch.setattr(cli, "load_config", lambda _: config)
    command = ["job", "start", "fixture", "check", "--idempotency-key", "limits"]
    limits = ["--unit-limit", "MemoryMax=2G", "--unit-limit", "MemorySwapMax=0"]
    child = ["--", "proof"]

    assert cli.main(command + limits + child) == cli.EXIT_OK
    started = json.loads(capsys.readouterr().out)
    # Explicitly capped jobs already have zero swap.
    equivalent = ["--unit-limit=MemoryMax=2048M"]
    assert cli.main(command + equivalent + child) == cli.EXIT_OK
    replay = json.loads(capsys.readouterr().out)
    assert replay["reused"] and replay["job_id"] == started["job_id"]
    assert cli.main(command + ["--unit-limit=MemoryMax=1G"] + child) == cli.EXIT_REFUSED
    assert "different launch request" in capsys.readouterr().err
    assert len(fake_pueue.added) == 1

    _, launch_path = fake_pueue.added[0]["command"]
    for attempt in (1, 2):
        assert main([launch_path]) == 0
        argv = fake_systemd.run_argv()
        assert f"--unit={unit_for(launch_path, 'disposable')}" in argv
        assert f"--slice={run_module.pool_slice('disposable')}" in argv
        boundary = argv.index("--")
        assert [value for value in argv[:boundary] if value.startswith("Memory")] == [
            # No swap beyond the explicit memory limit.
            "MemorySwapMax=0",
            "MemoryMax=2147483648",
        ]
        for setting in (
            "MemoryMax=2147483648",
            "MemorySwapMax=0",
            "ReadOnlyPaths=/fixture",
        ):
            assert argv[argv.index(setting) - 1] == "-p"
        # The installed runner resolves coreutils at build time.
        assert Path(argv[boundary + 1]).name == "env"
        assert argv[boundary + 2 :] == ["printf", "%s", "proof"]
        log = config.jobs_dir / f"{started['job_id']}.log"
        outcome = json.loads(outcome_path_for(log).read_text())
        assert (outcome["outcome"], outcome["attempt"]) == ("success", attempt)
        assert log.read_text() == "proof"
        if attempt == 1:
            fake_pueue.succeed(started["task_id"])
            assert cli.main(["job", "retry", str(started["task_id"])]) == cli.EXIT_OK
            assert fake_pueue.restarted == [started["task_id"]]


def test_path_properties_bound_what_the_unit_can_reach(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    launch = write_launch(
        tmp_path,
        pool="codex",
        unit_properties=[
            "ReadOnlyPaths=/realm/project/x",
            "ReadWritePaths=/realm/project/x/.git",
            "InaccessiblePaths=-/mnt/nvme-1tb/development/worktree/x-other",
        ],
    )

    assert main([str(launch)]) == 0

    argv = fake_systemd.run_argv()
    for setting in (
        "ReadOnlyPaths=/realm/project/x",
        "ReadWritePaths=/realm/project/x/.git",
        "InaccessiblePaths=-/mnt/nvme-1tb/development/worktree/x-other",
    ):
        assert argv[argv.index(setting) - 1] == "-p"


@pytest.mark.parametrize(
    "setting",
    [
        "--property=Delegate=yes",
        "ExecStartPost=/bin/sh -c evil",
        "User=root",
        "Delegate=yes",
        "UnsetEnvironment=FIXTURE",
        "MemoryMax=; rm -rf /",
        "ReadOnlyPaths=relative/path",
        "InaccessiblePaths=/a /b",
        "BindPaths=/realm/project/x",
        "IOReadBandwidthMax=/realm 0",
        "IOWriteBandwidthMax=/realm infinity",
        "IOReadBandwidthMax=/realm 20M\nUser=root",
    ],
)
def test_a_property_that_does_not_bound_the_task_is_refused(
    tmp_path: Path, setting: str
) -> None:
    """A launch input may lower what its own task consumes, and nothing else."""
    launch = write_launch(tmp_path, unit_properties=[setting])

    assert main([str(launch)]) == REFUSED_EXIT_CODE


def test_a_declared_scratch_is_created_exported_and_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCTL_NVME_SCRATCH_ROOT", str(tmp_path / "scratch-root"))
    scratch = tmp_path / "scratch-root" / "job-a"
    launch = write_launch(
        tmp_path,
        argv=[
            "sh",
            "-c",
            'test "$TMPDIR" = "$AGENTCTL_SCRATCH" '
            '&& test "$DEVKIT_SCRATCH" = "$AGENTCTL_SCRATCH" '
            "&& temporary=$(mktemp) "
            '&& dd if=/dev/zero of="$temporary" bs=1024 count=4 '
            "2>/dev/null "
            '&& printf \'{"scratch": "%s", "temporary": "%s"}\' "$AGENTCTL_SCRATCH" "$temporary"',
        ],
        result_kind="json",
        result_path=str(tmp_path / "job-a.result"),
        scratch={"kind": "nvme", "path": str(scratch)},
    )

    assert main([str(launch)]) == 0

    assert not scratch.exists() and (tmp_path / "scratch-root").is_dir()
    # The result artifact carries the command's stdout and nothing agentctl added.
    document = json.loads((tmp_path / "job-a.result").read_text())
    assert document["scratch"] == str(scratch)
    assert Path(document["temporary"]).parent == scratch


def test_every_job_gets_scratch_on_disk_that_ends_with_it(tmp_path: Path) -> None:
    """A job that declared no tier still writes temporary files into its own
    directory, and nothing of it remains after the job."""
    scratch = tmp_path / "nvme" / "job-a"
    launch = write_launch(
        tmp_path,
        argv=["sh", "-c", 'test "$TMPDIR" = "$AGENTCTL_SCRATCH" && mktemp'],
    )

    assert main([str(launch)]) == 0
    assert Path(log_of(tmp_path).strip()).parent == scratch
    assert not scratch.exists()
    assert "scratch" not in outcome_of(tmp_path)


def test_a_launch_input_without_scratch_is_refused(tmp_path: Path) -> None:
    launch = write_launch(tmp_path, argv=["sh", "-c", "exit 0"], scratch=None)

    assert main([str(launch)]) == REFUSED_EXIT_CODE


def test_a_refused_launch_leaves_no_scratch_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command that never started still owned a directory; it goes with the run."""
    monkeypatch.setenv("AGENTCTL_NVME_SCRATCH_ROOT", str(tmp_path / "scratch-root"))
    scratch = tmp_path / "scratch-root" / "job-a"
    launch = write_launch(
        tmp_path,
        argv=["agentctl-no-such-command"],
        scratch={"kind": "nvme", "path": str(scratch)},
    )

    assert main([str(launch)]) == REFUSED_EXIT_CODE
    assert not scratch.exists()


def test_a_scratch_path_outside_its_tier_root_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wrapper removes this directory afterwards; it must own it first."""
    monkeypatch.setenv("AGENTCTL_NVME_SCRATCH_ROOT", str(tmp_path / "scratch-root"))
    elsewhere = tmp_path / "elsewhere"
    launch = write_launch(
        tmp_path,
        argv=["sh", "-c", "exit 0"],
        scratch={"kind": "nvme", "path": str(elsewhere)},
    )

    assert main([str(launch)]) == REFUSED_EXIT_CODE
    assert not elsewhere.exists()

    unknown = write_launch(
        tmp_path,
        name="unknown.json",
        scratch={"kind": "disk", "path": str(tmp_path / "scratch-root" / "job-a")},
    )
    assert main([str(unknown)]) == REFUSED_EXIT_CODE


def test_a_failing_command_reports_its_own_exit_status(tmp_path: Path) -> None:
    launch = write_launch(tmp_path, argv=["sh", "-c", "exit 3"])

    assert main([str(launch)]) == 3
    outcome = outcome_of(tmp_path)
    assert {
        key: outcome[key]
        for key in ("outcome", "exit_code", "unit", "pool", "systemd_result")
    } == {
        "outcome": "failed",
        "exit_code": 3,
        "unit": None,
        "pool": None,
        "systemd_result": None,
    }


def test_a_failing_service_reports_the_main_process_status(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    """The status is read from the unit, not from `systemd-run`'s own exit."""
    fake_systemd.terminal(Result="exit-code", ExecMainStatus="3")
    launch = write_launch(tmp_path, pool="normal", argv=["sh", "-c", "exit 3"])

    assert main([str(launch)]) == 3
    assert outcome_of(tmp_path)["outcome"] == "failed"
    assert outcome_of(tmp_path)["systemd_result"] == "exit-code"


def test_a_typed_result_is_stdout_alone_and_the_log_keeps_the_diagnostics(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    """Merging stderr into the artifact corrupts every JSON receipt."""
    launch = write_launch(
        tmp_path,
        pool="normal",
        argv=["sh", "-c", "echo warming up >&2; printf '{\"passed\": 4}'"],
        result_kind="json",
        result_path=str(tmp_path / "job-a.result"),
    )

    assert main([str(launch)]) == 0

    assert json.loads((tmp_path / "job-a.result").read_text()) == {"passed": 4}
    assert "warming up" in log_of(tmp_path)
    argv = fake_systemd.run_argv()
    assert f"StandardOutput=file:{(tmp_path / 'job-a.result').resolve()}" in argv
    assert f"StandardError=append:{(tmp_path / 'job-a.log').resolve()}" in argv


def test_the_declared_timeout_is_the_unit_runtime_limit(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    fake_systemd.terminal(Result="timeout")
    launch = write_launch(tmp_path, pool="normal", timeout_seconds=7)

    assert main([str(launch)]) == TIMEOUT_EXIT_CODE

    assert "RuntimeMaxSec=7" in fake_systemd.run_argv()
    assert "unit runtime deadline expired" in log_of(tmp_path)
    assert outcome_of(tmp_path)["outcome"] == "timeout"


@pytest.mark.parametrize("lost_ack", [False, True])
def test_native_deadline_extension_does_not_stop_an_active_unit(
    tmp_path: Path,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
    monkeypatch: pytest.MonkeyPatch,
    lost_ack: bool,
) -> None:
    launch = write_launch(tmp_path, pool="normal", timeout_seconds=1)
    original_start = run_module._start_service
    original_snapshot = run_module._unit_snapshot
    original_control = run_module._systemctl
    state = {"admitted": False, "active": False, "observations": 0, "clock": 0.0}
    early_stops: list[str] = []

    def started(*args: Any, **kwargs: Any):
        client = original_start(*args, **kwargs)
        assert client is not None and client.returncode == 0
        state.update(admitted=True, active=True)
        # The native owner has extended its execution deadline. Only its
        # eventual terminal observation decides when cleanup can stop it.
        return subprocess.CompletedProcess(client.args, 1 if lost_ack else 0)

    def snapshot(unit: str):
        if not state["admitted"]:
            return original_snapshot(unit)
        state["observations"] += 1
        state["clock"] += 60
        if lost_ack and state["observations"] == 1:
            return None  # The acknowledgement and first property read were lost.
        if state["observations"] < 4:
            return {
                "LoadState": "loaded",
                "ActiveState": "active",
                "SubState": "running",
            }
        state["active"] = False
        return {
            "LoadState": "loaded",
            "ActiveState": "active",
            "SubState": "exited",
            "Result": "success",
            "ExecMainStatus": "0",
            "ExecMainCode": "exited",
        }

    def control(*args: str, **kwargs: Any):
        if args[0] == "stop" and state["active"]:
            early_stops.append(args[-1])
        return original_control(*args, **kwargs)

    monkeypatch.setattr(run_module, "_start_service", started)
    monkeypatch.setattr(run_module, "_unit_snapshot", snapshot)
    monkeypatch.setattr(run_module, "_systemctl", control)
    monkeypatch.setattr(
        run_module,
        "time",
        SimpleNamespace(
            monotonic=lambda: state["clock"],
            sleep=lambda delay: None,
            time_ns=time.time_ns,
            strftime=time.strftime,
            gmtime=time.gmtime,
        ),
    )
    status = main([str(launch)])
    assert (status, early_stops) == (0, [])
    assert state["observations"] >= 4
    assert outcome_of(tmp_path)["outcome"] == "success"
    assert "RuntimeMaxSec=1" in fake_systemd.run_argv()


def test_outside_the_queue_the_timeout_is_enforced_by_the_wrapper(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "still-running"
    launch = write_launch(
        tmp_path,
        argv=["sh", "-c", f"(sleep 30; touch {marker}) & sleep 30"],
        timeout_seconds=1,
    )

    assert main([str(launch)]) == TIMEOUT_EXIT_CODE

    assert "timed out after 1 seconds" in log_of(tmp_path)
    assert subprocess.run(["sleep", "2"], check=False).returncode == 0
    assert not marker.exists()


def test_a_cancel_marker_turns_a_stopped_unit_into_a_cancellation(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    """`systemctl stop` ends the wait with success; only the marker says why."""
    marker = cancel_marker_for(tmp_path / "job-a.log")
    marker.write_text(json.dumps({"attempt": 1}))
    launch = write_launch(tmp_path, pool="normal", argv=["sh", "-c", f"touch {marker}"])

    assert main([str(launch)]) == CANCELLED_EXIT_CODE

    assert outcome_of(tmp_path)["outcome"] == "cancelled"
    assert not marker.exists()
    assert events(tmp_path)[-1]["outcome"] == "cancelled"


def test_runner_outcome_retains_request_after_consuming_cancel_marker(
    tmp_path: Path,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
) -> None:
    from agentctl import artifacts

    request = {
        "attempt": 1,
        "actor": "fixture-worker",
        "reason": "stop requested",
        "uid": 1000,
        "requested_at": "2026-01-01T00:00:00+00:00",
    }
    log = tmp_path / "job-a.log"
    destination = artifacts.cancellation_path(log, 1)
    destination.parent.mkdir()
    destination.write_text(json.dumps(request))
    marker = cancel_marker_for(log)
    marker.write_text(json.dumps({"attempt": 1}))
    launch = write_launch(tmp_path, pool="normal")
    assert main([str(launch)]) == CANCELLED_EXIT_CODE
    assert outcome_of(tmp_path)["cancellation"] == request
    assert not marker.exists()


def test_refused_attempt_retains_cancel_request_without_claiming_cancellation(
    tmp_path: Path,
) -> None:
    from agentctl import artifacts

    request = {"attempt": 1, "actor": "fixture-worker", "reason": "stop requested"}
    destination = artifacts.cancellation_path(tmp_path / "job-a.log", 1)
    destination.parent.mkdir()
    destination.write_text(json.dumps(request))
    launch = write_launch(tmp_path, working_directory=str(tmp_path / "missing"))
    assert main([str(launch)]) == REFUSED_EXIT_CODE
    assert outcome_of(tmp_path)["outcome"] == "refused"
    assert outcome_of(tmp_path)["cancellation"] == request


def test_cancel_during_preparation_prevents_service_creation(
    tmp_path: Path,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation after allocation remains attached through Git preparation.

    Anti-vacuity: the old unconditional marker unlink let this workload create
    its side-effect file and return success.
    """
    side_effect = tmp_path / "workload-started"
    launch = write_launch(
        tmp_path,
        pool="normal",
        tree_receipt={},
        environment_receipt={},
        argv=["sh", "-c", f"touch {side_effect}"],
    )
    marker = cancel_marker_for(tmp_path / "job-a.log")

    def cancel_during_git(_cwd: Path) -> dict[str, Any]:
        marker.write_text(json.dumps({"attempt": 1}))
        return {"status": "unavailable"}

    monkeypatch.setattr(run_module, "git_observation", cancel_during_git)

    assert main([str(launch)]) == CANCELLED_EXIT_CODE

    assert not side_effect.exists()
    assert fake_systemd.run_argv() == []
    assert outcome_of(tmp_path)["outcome"] == "cancelled"
    assert events(tmp_path)[-1]["outcome"] == "cancelled"


def test_property_failures_do_not_hold_the_cancellation_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown unit state after launch does not block cancellation.

    systemd-run's default service mode waits for startup, and Type=exec makes
    its successful return an exec acknowledgement. Property reads happen after
    that acknowledgement and
    outside the allocation lock, so a temporary observation failure cannot
    strand cancellation behind the workload.
    """
    marker = cancel_marker_for(tmp_path / "job-a.log")
    root = tmp_path / "job-a.attempts"
    root.mkdir()
    observation_failed = threading.Event()
    cancellation_finished = threading.Event()
    outcome: list[tuple[run_module.Outcome, int]] = []

    def admitted(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    def observation(_unit: str) -> dict[str, str] | None:
        if not marker.exists():
            observation_failed.set()
            return None
        return {"LoadState": "not-found"}

    monkeypatch.setattr(run_module.subprocess, "run", admitted)
    monkeypatch.setattr(run_module, "_unit_snapshot", observation)

    def run_and_observe() -> None:
        client = run_module._start_service(["systemd-run", "--quiet"], marker, 1, None)
        assert client is not None
        properties = run_module._wait_for_unit("fixture.service")
        outcome.append(
            run_module._classify(run_module._marker_targets(marker, 1), properties)
        )

    submitter = threading.Thread(target=run_and_observe)
    submitter.start()
    assert observation_failed.wait(5)

    def cancel() -> None:
        with (root / ".allocation.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            marker.write_text(json.dumps({"attempt": 1}))
            fcntl.flock(lock, fcntl.LOCK_UN)
        cancellation_finished.set()

    canceller = threading.Thread(target=cancel)
    canceller.start()
    assert cancellation_finished.wait(5)
    submitter.join(5)
    canceller.join(5)
    assert not submitter.is_alive() and not canceller.is_alive()
    assert outcome == [(run_module.Outcome.CANCELLED, CANCELLED_EXIT_CODE)]
    assert json.loads(marker.read_text()) == {"attempt": 1}


@pytest.mark.parametrize("missing", [False, True])
def test_observation_outage_retains_ownership_until_authoritative_state(
    monkeypatch: pytest.MonkeyPatch, missing: bool
) -> None:
    terminal = {
        "LoadState": "loaded",
        "ActiveState": "inactive",
        "Result": "timeout",
        "ExecMainStatus": "15",
        "ExecMainCode": "killed",
    }
    observations = iter(
        [
            None,
            None,
            {"LoadState": "loaded", "ActiveState": "inactive", "Job": "7"},
            {"LoadState": "not-found"} if missing else terminal,
        ]
    )
    monkeypatch.setattr(run_module, "_unit_snapshot", lambda unit: next(observations))
    monkeypatch.setattr(run_module.time, "sleep", lambda delay: None)
    properties = run_module._wait_for_unit("fixture.service")
    assert properties == ({} if missing else terminal)
    assert run_module._classify(False, properties) == (
        (run_module.Outcome.VANISHED, VANISHED_EXIT_CODE)
        if missing
        else (run_module.Outcome.TIMEOUT, TIMEOUT_EXIT_CODE)
    )


def test_unit_wait_backs_off_to_a_bounded_poll_rate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long job must not poll the shared user manager at 20 Hz for its whole
    run: two dozen such waiters starve the manager's job dispatch."""
    clock = [0.0]
    delays: list[float] = []
    observations = [0]

    def sleep(delay: float) -> None:
        delays.append(delay)
        clock[0] += delay

    def snapshot(_unit: str) -> dict[str, str]:
        observations[0] += 1
        state = "inactive" if clock[0] >= 600 else "active"
        return {"LoadState": "loaded", "ActiveState": state}

    monkeypatch.setattr(run_module, "_unit_snapshot", snapshot)
    monkeypatch.setattr(run_module.time, "sleep", sleep)

    properties = run_module._wait_for_unit("fixture.service")

    assert properties == {"LoadState": "loaded", "ActiveState": "inactive"}
    assert delays[0] == run_module.UNIT_POLL_INITIAL_SECONDS
    assert max(delays) == run_module.UNIT_POLL_MAX_SECONDS
    # Ten minutes of running cost a few hundred observations, not 12,000.
    assert observations[0] < 600 / run_module.UNIT_POLL_MAX_SECONDS + 20


def test_main_pid_exit_prompts_a_snapshot_without_classifying_the_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    running = {"LoadState": "loaded", "ActiveState": "active", "MainPID": "4200"}
    terminal = {"LoadState": "loaded", "ActiveState": "failed", "Result": "timeout"}
    observations = iter([running, running, terminal])
    opened: list[int] = []
    sleeps: list[float] = []

    def gone(pid: int) -> int:
        opened.append(pid)
        raise ProcessLookupError

    monkeypatch.setattr(run_module, "_unit_snapshot", lambda unit: next(observations))
    monkeypatch.setattr(run_module.os, "pidfd_open", gone, raising=False)
    monkeypatch.setattr(run_module.time, "sleep", sleeps.append)

    assert run_module._wait_for_unit("fixture.service") == terminal
    assert opened == [4200]
    # The first exit hint triggers an immediate read. If systemd still reports
    # that PID, back off instead of waking repeatedly on its exit.
    assert sleeps == [run_module.UNIT_POLL_INITIAL_SECONDS]


def test_main_pid_wait_is_bounded_by_the_next_systemd_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    running = {"LoadState": "loaded", "ActiveState": "active", "MainPID": "4200"}
    observations = iter([running, {"LoadState": "not-found"}])
    waits: list[int] = []
    fd, write_fd = os.pipe()
    os.close(write_fd)

    def poll(timeout: int) -> list[tuple[int, int]]:
        waits.append(timeout)
        return []

    # Reusing the PID between a snapshot and pidfd_open may attach to a
    # different process. Even if that process stays alive, the unit's next
    # status read still controls the result.
    monkeypatch.setattr(run_module, "_unit_snapshot", lambda unit: next(observations))
    monkeypatch.setattr(run_module.os, "pidfd_open", lambda pid: fd, raising=False)
    monkeypatch.setattr(
        run_module.select,
        "poll",
        lambda: SimpleNamespace(register=lambda *args: None, poll=poll),
    )

    assert run_module._wait_for_unit("fixture.service") == {}
    assert waits == [round(run_module.UNIT_POLL_INITIAL_SECONDS * 1000)]
    with pytest.raises(OSError):
        os.fstat(fd)


def test_retry_discards_predecessor_cancel_but_keeps_new_attempt_cancel(
    tmp_path: Path,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch = write_launch(
        tmp_path, pool="normal", argv=["true"], tree_receipt={}, environment_receipt={}
    )
    marker = cancel_marker_for(tmp_path / "job-a.log")
    assert main([str(launch)]) == 0

    # A delayed cancel from attempt one is stale when attempt two allocates.
    marker.write_text(json.dumps({"attempt": 1}))

    def cancel_attempt_two(_cwd: Path) -> dict[str, Any]:
        marker.write_text(json.dumps({"attempt": 2}))
        return {"status": "unavailable"}

    monkeypatch.setattr(run_module, "git_observation", cancel_attempt_two)

    assert main([str(launch)]) == CANCELLED_EXIT_CODE

    records = artifacts.attempts(json.loads(launch.read_text()))
    assert len(records) == 2
    assert (
        json.loads(Path(records[0]["artifacts"]["outcome"]).read_text())["outcome"]
        == "success"
    )
    assert (
        json.loads(Path(records[1]["artifacts"]["outcome"]).read_text())["outcome"]
        == "cancelled"
    )


def test_a_unit_that_cannot_be_observed_after_the_wait_is_vanished(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    """A failed unit stays loaded; one that is gone after a failing wait is lost."""
    fake_systemd.show.write_text("LoadState=not-found\nResult=success\n")
    launch = write_launch(tmp_path, pool="normal", argv=["sh", "-c", "exit 3"])

    assert main([str(launch)]) == VANISHED_EXIT_CODE

    assert outcome_of(tmp_path)["outcome"] == "vanished"
    assert "vanished" in log_of(tmp_path)


def test_run_retains_unit_and_scratch_until_observation_recovers(
    tmp_path: Path,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_start, original_snapshot = (
        run_module._start_service,
        run_module._unit_snapshot,
    )
    state = {"admitted": False, "clock": 0.0, "outages": 0}
    scratch_root = tmp_path / "scratch"
    monkeypatch.setenv("AGENTCTL_NVME_SCRATCH_ROOT", str(scratch_root))
    scratch = scratch_root / "job-a"
    launch = write_launch(
        tmp_path,
        pool="normal",
        timeout_seconds=1,
        scratch={"kind": "nvme", "path": str(scratch)},
    )

    def start(*args, **kwargs):
        client = original_start(*args, **kwargs)
        state["admitted"] = True
        return client

    def snapshot(unit):
        if state["admitted"] and state["outages"] < 2:
            state["clock"] += 60
            state["outages"] += 1
            # An unavailable manager does not mean the command completed.
            assert scratch.exists()
            assert not outcome_path_for(tmp_path / "job-a.log").exists()
            assert [
                call for call in fake_systemd.systemctl_calls() if "stop" in call
            ] == [["systemctl", "--user", "stop", unit_for(launch, "normal")]]
            return None
        return original_snapshot(unit)

    monkeypatch.setattr(run_module, "_start_service", start)
    monkeypatch.setattr(run_module, "_unit_snapshot", snapshot)
    monkeypatch.setattr(
        run_module,
        "time",
        SimpleNamespace(
            monotonic=lambda: state["clock"],
            sleep=time.sleep,
            time_ns=time.time_ns,
            strftime=time.strftime,
            gmtime=time.gmtime,
        ),
    )
    assert main([str(launch)]) == 0
    assert state["outages"] == 2
    assert not scratch.exists()
    assert outcome_of(tmp_path)["outcome"] == "success"


def test_the_unit_description_names_the_daemon_pool_and_task(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue, monkeypatch
) -> None:
    launch = write_launch(tmp_path, pool="normal")
    task_id = fake_pueue.add(
        group="normal",
        label="fixture:check",
        command=("agentctl-run", str(launch)),
        working_directory=tmp_path,
    )

    monkeypatch.setenv("PUEUE_ID", str(task_id))
    assert main([str(launch)]) == 0
    assert f"--description={described('normal', task_id)}" in fake_systemd.run_argv()
    assert [event["task_id"] for event in events(tmp_path)] == [task_id, task_id]


def test_queued_runner_keeps_its_configuration_across_activation(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue, monkeypatch
) -> None:
    fake_pueue.groups["compile"] = 1
    old = os.environ["AGENTCTL_CONFIG"]
    launch = write_launch(
        tmp_path,
        pool="compile",
        environment={"PATH": os.environ["PATH"], "AGENTCTL_CONFIG": old},
    )
    newer = tmp_path / "new.json"
    newer.write_text('{"operations":{"fixture":{"check":{"futureSetting":true}}}}')
    monkeypatch.setenv("AGENTCTL_CONFIG", str(newer))

    assert main([str(launch)]) == 0
    assert "--slice=agent-ctl-compile.slice" in fake_systemd.run_argv()


def test_a_pool_the_host_does_not_declare_runs_under_the_disposable_slice(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    fake_pueue.groups["fixture-land"] = 1
    launch = write_launch(tmp_path, pool="fixture-land")

    assert main([str(launch)]) == 0

    argv = fake_systemd.run_argv()
    assert "--slice=agent-ctl-disposable.slice" in argv
    assert f"--unit={unit_for(launch, 'fixture-land')}" in argv


@pytest.mark.parametrize(
    "pool", ["compile", "background", "measure", "system-build", "codex", "service"]
)
def test_each_declared_pool_runs_in_its_own_slice(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue, pool: str
) -> None:
    fake_pueue.groups[pool] = 1
    launch = write_launch(tmp_path, pool=pool)

    assert main([str(launch)]) == 0

    assert f"--slice=agent-ctl-{pool}.slice" in fake_systemd.run_argv()


def test_a_killed_process_ends_the_whole_job_unit(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    launch = write_launch(tmp_path, pool="normal")

    assert main([str(launch)]) == 0

    argv = fake_systemd.run_argv()
    assert "OOMPolicy=kill" in argv


def test_a_job_is_the_first_choice_of_the_out_of_memory_killer(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    launch = write_launch(tmp_path, pool="normal")

    assert main([str(launch)]) == 0

    assert "OOMScoreAdjust=800" in fake_systemd.run_argv()


def test_an_out_of_memory_kill_reports_the_observed_outcome(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    fake_systemd.terminal(Result="oom-kill", ExecMainCode="killed", ExecMainStatus="9")
    launch = write_launch(tmp_path, pool="normal")

    assert main([str(launch)]) == OUT_OF_MEMORY_EXIT_CODE

    record = outcome_of(tmp_path)
    assert record["outcome"] == "out-of-memory"
    assert record["systemd_result"] == "oom-kill"
    assert "killed: out of memory (docs/resource-control.md)" in log_of(tmp_path)


def test_output_larger_than_eight_mb_is_preserved_completely(tmp_path: Path) -> None:
    launch = write_launch(
        tmp_path, argv=["sh", "-c", f"yes x | head -c {MAX_LOG_BYTES * 3}"]
    )

    assert main([str(launch)]) == 0

    log = log_of(tmp_path)
    assert len(log) == MAX_LOG_BYTES * 3
    assert log == "x\n" * (MAX_LOG_BYTES * 3 // 2)


def test_the_environment_is_exactly_what_the_descriptor_declared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MUST_NOT_INHERIT", "leaked")
    launch = write_launch(
        tmp_path,
        argv=["sh", "-c", "env"],
        environment={"PATH": os.environ["PATH"], "DECLARED": "yes"},
        unset_environment=["DECLARED", "MUST_NOT_INHERIT"],
    )

    assert main([str(launch)]) == 0

    assert "DECLARED=yes" in log_of(tmp_path)
    assert "MUST_NOT_INHERIT" not in log_of(tmp_path)


def test_transient_service_preserves_the_recorded_arguments(tmp_path: Path) -> None:
    user_manager()
    arguments = ["$WORDS", "${WORDS}", 'print("${args[@]}")', "$$", "", "a b"]
    launch = write_launch(
        tmp_path,
        pool="fixture",
        argv=[
            sys.executable,
            "-c",
            "import json,sys; print(json.dumps(sys.argv[1:]))",
            *arguments,
        ],
        environment={"PATH": os.environ["PATH"], "WORDS": "two words"},
    )

    assert main([str(launch)]) == 0
    assert json.loads(log_of(tmp_path)) == arguments


@pytest.mark.parametrize("unset", [False, True], ids=["control", "unset"])
def test_transient_service_honors_unset_and_preserves_explicit_values(
    tmp_path: Path, unset: bool
) -> None:
    user_manager()
    launch = write_launch(
        tmp_path,
        pool="fixture",
        argv=[
            sys.executable,
            "-c",
            "import os; print('INVOCATION_ID' in os.environ); "
            "print(os.environ.get('CARGO_TARGET_DIR'))",
        ],
        environment={"PATH": os.environ["PATH"], "CARGO_TARGET_DIR": "target"},
        unset_environment=["INVOCATION_ID", "CARGO_TARGET_DIR"] if unset else [],
    )

    assert main([str(launch)]) == 0
    # systemd supplies a fresh invocation ID to each service.
    assert log_of(tmp_path).splitlines() == [str(not unset), "target"]


def test_a_command_that_cannot_start_is_a_refusal_not_a_crash(tmp_path: Path) -> None:
    launch = write_launch(tmp_path, argv=["definitely-not-a-command"])

    assert main([str(launch)]) == REFUSED_EXIT_CODE

    assert "could not start" in log_of(tmp_path)


@pytest.mark.parametrize(
    "overrides",
    (
        {"argv": []},
        {"argv": "true"},
        {"timeout_seconds": 0},
        {"timeout_seconds": True},
        {"result_kind": "invented"},
        {"environment": {"PATH": 3}},
        {"unset_environment": "ONE"},
        {"unset_environment": ["ONE TWO"]},
        {"unset_environment": ["ONE=value"]},
        {"unset_environment": [3]},
    ),
)
def test_a_malformed_launch_input_refuses_before_running_anything(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    launch = write_launch(tmp_path, **overrides)

    assert main([str(launch)]) == REFUSED_EXIT_CODE

    assert not (tmp_path / "job-a.log").exists()
    assert events(tmp_path) == []


def test_an_absent_launch_input_refuses(tmp_path: Path) -> None:
    assert main([str(tmp_path / "absent.json")]) == REFUSED_EXIT_CODE


def test_a_vanished_working_directory_refuses_before_running(tmp_path: Path) -> None:
    launch = write_launch(
        tmp_path,
        argv=["sh", "-c", "echo ran > ran"],
        working_directory=str(tmp_path / "gone"),
    )

    assert main([str(launch)]) == REFUSED_EXIT_CODE

    assert "working directory is gone" in log_of(tmp_path)
    assert not (tmp_path / "ran").exists()
    outcome = outcome_path_for(tmp_path / "job-a.log")
    assert outcome.stat().st_mode & 0o777 == 0o600
    assert not list(outcome.parent.glob(f".{outcome.name}.atomic-tmp-*"))

    (finished,) = events(tmp_path)
    assert finished["phase"] == "finished"
    assert finished["project"] == "fixture" and finished["operation"] == "check"
    assert finished["outcome"] == "refused"
    canonical = tmp_path / "job-a.attempts" / "1" / "output.outcome"
    assert finished["outcome_ref"]["path"] == str(canonical)
    payload = canonical.read_bytes()
    assert finished["outcome_ref"]["sha256"] == hashlib.sha256(payload).hexdigest()
    assert json.loads(payload)["outcome"] == "refused"


def test_the_launch_input_survives_for_a_restart(tmp_path: Path) -> None:
    launch = write_launch(tmp_path)

    assert main([str(launch)]) == 0
    assert launch.exists()
    assert main([str(launch)]) == 0


def test_the_job_ends_with_its_command_and_ends_what_it_left_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_pueue: FakePueue
) -> None:
    """Proven against the user manager: the command exits at once and leaves
    a child that would run for five minutes. The job is over when the command
    exits, and the child does not outlive it to hold the pool slot."""
    user_manager()
    monkeypatch.setenv("PUEUE_GROUP", "fixture")
    child = tmp_path / "child.pid"
    launch = write_launch(
        tmp_path,
        argv=["sh", "-c", f"sleep 300 & echo $! > {child}; exit 0"],
        timeout_seconds=600,
    )

    started = time.monotonic()
    assert main([str(launch)]) == 0
    elapsed = time.monotonic() - started

    assert elapsed < 60, "the wrapper waited for the command's leftover child"
    assert outcome_of(tmp_path)["outcome"] == "success"
    assert outcome_of(tmp_path)["unit"] == unit_for(launch, "fixture")
    assert not Path(f"/proc/{child.read_text().strip()}").exists()


def test_retry_stops_the_unit_left_by_its_killed_wrapper(
    tmp_path: Path,
) -> None:
    user_manager()
    ready = tmp_path / "ready"
    launch = write_launch(
        tmp_path,
        pool="fixture",
        argv=[
            sys.executable,
            "-c",
            "import os,signal;from pathlib import Path;"
            f"Path({str(ready)!r}).write_text(str(os.getpid()));signal.pause()",
        ],
    )
    unit = unit_for(launch, "fixture")
    wrapper = subprocess.Popen(
        [sys.executable, "-m", "agentctl.run", str(launch)],
        env=child_environment(
            PYTHONPATH=os.pathsep.join(
                filter(None, (str(Path(__file__).parent), os.environ.get("PYTHONPATH")))
            ),
        ),
    )
    try:
        deadline = time.monotonic() + 30
        while not ready.exists():
            assert time.monotonic() < deadline, "the command never started"
            time.sleep(0.01)
        pid = int(ready.read_text())
        wrapper.kill()
        wrapper.wait()
        assert Path(f"/proc/{pid}").exists()

        document = json.loads(launch.read_text())
        document["argv"] = ["true"]
        launch.write_text(json.dumps(document))
        assert (tmp_path / "nvme" / "job-a").is_dir()
        assert main([str(launch)]) == 0
        assert not Path(f"/proc/{pid}").exists()
        # The killed attempt's scratch went with its unit; the retry's with it.
        assert not (tmp_path / "nvme" / "job-a").exists()
        assert run_module.unit_properties(unit) == {}
        assert outcome_of(tmp_path)["attempt"] == 2
    finally:
        run_module._systemctl("stop", unit)
        run_module._systemctl("reset-failed", unit)
        if wrapper.poll() is None:
            wrapper.kill()
            wrapper.wait()


def test_a_restarted_task_accounts_its_outcome_again(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue, monkeypatch
) -> None:
    """`pueue restart --in-place` reruns the same command line; each run
    leaves its own outcome record and a paired start/finish."""
    launch = write_launch(tmp_path, pool="normal", argv=["sh", "-c", "exit 3"])
    fake_systemd.terminal(Result="exit-code", ExecMainStatus="3")
    task_id = fake_pueue.add(
        group="normal",
        label="fixture:check",
        command=("agentctl-run", str(launch)),
        working_directory=tmp_path,
    )
    monkeypatch.setenv("PUEUE_ID", str(task_id))
    assert main([str(launch)]) == 3
    assert outcome_of(tmp_path)["outcome"] == "failed"
    fake_pueue.fail(task_id, exit_code=3)

    fake_pueue.restart(task_id)
    fake_pueue.running(task_id)
    fake_systemd.terminal()
    assert main([str(launch)]) == 0

    outcome = outcome_of(tmp_path)
    assert {
        key: outcome[key]
        for key in ("outcome", "exit_code", "unit", "pool", "systemd_result")
    } == {
        "outcome": "success",
        "exit_code": 0,
        "unit": unit_for(launch, "normal"),
        "pool": "normal",
        "systemd_result": "success",
    }
    spooled = events(tmp_path)
    assert [(e["phase"], e.get("outcome")) for e in spooled] == [
        ("started", None),
        ("finished", "failed"),
        ("started", None),
        ("finished", "success"),
    ]
    assert {e["task_id"] for e in spooled if e["phase"] == "finished"} == {task_id}
    assert [
        json.loads(Path(e["outcome_ref"]["path"]).read_text())["exit_code"]
        for e in spooled
        if e["phase"] == "finished"
    ] == [3, 0]


def test_event_append_takes_the_spool_lock_and_repairs_a_torn_tail(
    tmp_path: Path,
) -> None:
    """Breaks if a lifecycle event writes while another spool writer holds
    the ledger lock, or appends after an interrupted line."""
    spool = tmp_path / "events.jsonl"
    spool.write_text('{"kind":"pressure"}\n{"kind":"torn')
    lock = os.open(tmp_path / "events.jsonl.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(lock, fcntl.LOCK_EX)
    writer = threading.Thread(
        target=run_module.append_event, args=(spool, {"kind": "queue-task"})
    )
    writer.start()
    writer.join(timeout=0.3)
    assert writer.is_alive()
    assert spool.read_text().endswith('"torn')
    fcntl.flock(lock, fcntl.LOCK_UN)
    os.close(lock)
    writer.join(timeout=5)
    assert not writer.is_alive()
    kinds = [json.loads(line)["kind"] for line in spool.read_text().splitlines()]
    assert kinds == ["pressure", "queue-task"]


@pytest.mark.parametrize("dirty", [False, True])
@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("subdirectory", [False, True])
def test_worker_exports_observed_native_provenance(
    tmp_path, fake_systemd, fake_pueue, dirty, linked, subdirectory
):
    import hashlib

    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "neutral",
        ],
        check=True,
    )
    (tmp_path / ".git/info/exclude").write_text("*\n!neutral.txt\n")
    (tmp_path / "neutral.txt").write_text("committed fixture")
    subprocess.run(["git", "-C", str(tmp_path), "add", "neutral.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "track neutral fixture",
        ],
        check=True,
    )
    head = subprocess.check_output(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True
    ).strip()
    if dirty:
        (tmp_path / "neutral.txt").write_text("uncommitted fixture")
    assert run_module.git_observation(tmp_path)["dirty"] is dirty
    root = tmp_path / "other-root" if linked else tmp_path
    fields = [
        "JOB_ID",
        "CORRELATION_ID",
        "PROJECT_ID",
        "OPERATION",
        "CHECKOUT_ID",
        "CHECKOUT_HEAD",
    ]
    command = (
        "import os,json;print(json.dumps({k:os.environ.get('AGENTCTL_'+k) for k in "
        + repr(fields)
        + "}))"
    )
    cwd = tmp_path / "sub" if subdirectory else tmp_path
    cwd.mkdir(exist_ok=True)
    launch = write_launch(
        tmp_path,
        pool="normal",
        project_root=str(root),
        working_directory=str(cwd),
        argv=[sys.executable, "-c", command],
        tree_receipt={"head": "stale-cache-head"},
        environment={
            "PATH": os.environ["PATH"],
            "AGENTCTL_CHECKOUT_HEAD": "parent-head",
            "AGENTCTL_CORRELATION_ID": "parent-request",
        },
    )
    assert main([str(launch)]) == 0
    row = json.loads(log_of(tmp_path))
    assert row == {
        "JOB_ID": "job-a",
        "CORRELATION_ID": "job-a",
        "PROJECT_ID": "fixture",
        "OPERATION": "check",
        "CHECKOUT_HEAD": head,
        "CHECKOUT_ID": (
            "worktree-" + hashlib.sha256(str(tmp_path).encode()).hexdigest()[:16]
            if linked
            else "default"
        ),
    }


def test_worker_does_not_invent_missing_checkout_evidence(
    tmp_path, fake_systemd, fake_pueue
):
    command = "import os,json;print(json.dumps({k:os.environ.get('AGENTCTL_'+k) for k in ['CHECKOUT_ID','CHECKOUT_HEAD']}))"
    launch = write_launch(
        tmp_path,
        pool="normal",
        argv=[sys.executable, "-c", command],
        environment={
            "PATH": os.environ["PATH"],
            "AGENTCTL_CHECKOUT_ID": "parent",
            "AGENTCTL_CHECKOUT_HEAD": "parent",
        },
    )
    assert main([str(launch)]) == 0
    assert json.loads(log_of(tmp_path)) == {"CHECKOUT_ID": None, "CHECKOUT_HEAD": None}


@pytest.mark.parametrize("status", [0, 1])
def test_real_terminal_status_is_captured_before_unit_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_pueue: FakePueue, status: int
) -> None:
    user_manager()
    monkeypatch.setenv("PUEUE_GROUP", "fixture")
    launch = write_launch(
        tmp_path, argv=[sys.executable, "-c", f"raise SystemExit({status})"]
    )

    assert main([str(launch)]) == status
    outcome = outcome_of(tmp_path)
    assert outcome["outcome"] == ("success" if status == 0 else "failed")
    assert outcome["exit_code"] == status
    assert outcome["systemd_result"] == ("success" if status == 0 else "exit-code")
    assert run_module.unit_properties(unit_for(launch, "fixture")) == {}


def test_real_unit_unload_after_startup_ack_is_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_pueue: FakePueue
) -> None:
    user_manager()
    monkeypatch.setenv("PUEUE_GROUP", "fixture")
    launch = write_launch(tmp_path, argv=["sleep", "60"])
    unit = unit_for(launch, "fixture")
    original = run_module._start_service

    def start_then_unload(*args: Any, **kwargs: Any) -> Any:
        client = original(*args, **kwargs)
        assert client is not None and client.returncode == 0
        run_module._systemctl("stop", unit)
        run_module._systemctl("reset-failed", unit)
        assert run_module.unit_properties(unit) == {}
        return client

    monkeypatch.setattr(run_module, "_start_service", start_then_unload)
    assert main([str(launch)]) == VANISHED_EXIT_CODE
    assert outcome_of(tmp_path)["outcome"] == "vanished"


def test_missing_unit_cannot_prove_command_success() -> None:
    assert run_module._classify(False, {}) == (
        run_module.Outcome.VANISHED,
        VANISHED_EXIT_CODE,
    )


def test_retained_exited_unit_is_a_terminal_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    properties = {
        "LoadState": "loaded",
        "ActiveState": "active",
        "SubState": "exited",
        "Result": "success",
        "ExecMainStatus": "0",
        "ExecMainCode": "exited",
    }
    monkeypatch.setattr(run_module, "_unit_snapshot", lambda _unit: properties)

    def unexpected_wait(_delay: float) -> None:
        raise AssertionError(
            "retained terminal state must be captured without polling again"
        )

    monkeypatch.setattr(run_module.time, "sleep", unexpected_wait)
    assert run_module._wait_for_unit("fixture.service") == properties


def test_real_cancellation_after_startup_keeps_its_outcome_and_releases_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_pueue: FakePueue
) -> None:
    user_manager()
    monkeypatch.setenv("PUEUE_GROUP", "fixture")
    launch = write_launch(tmp_path, argv=["sleep", "60"])
    unit = unit_for(launch, "fixture")
    marker = cancel_marker_for(tmp_path / "job-a.log")
    original = run_module._start_service

    def start_then_cancel(*args: Any, **kwargs: Any) -> Any:
        client = original(*args, **kwargs)
        assert client is not None and client.returncode == 0
        with (tmp_path / "job-a.attempts" / ".allocation.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            marker.write_text(json.dumps({"attempt": 1}))
            run_module._systemctl("stop", unit)
            fcntl.flock(lock, fcntl.LOCK_UN)
        return client

    monkeypatch.setattr(run_module, "_start_service", start_then_cancel)
    assert main([str(launch)]) == CANCELLED_EXIT_CODE
    assert outcome_of(tmp_path)["outcome"] == "cancelled"
    assert run_module.unit_properties(unit) == {}
    assert not marker.exists()


def test_running_unit_cannot_prove_command_success() -> None:
    properties = {
        "LoadState": "loaded",
        "ActiveState": "active",
        "SubState": "running",
        "Result": "success",
        "ExecMainStatus": "0",
        "ExecMainCode": "0",
    }
    assert run_module._classify(False, properties) == (
        run_module.Outcome.VANISHED,
        VANISHED_EXIT_CODE,
    )


@pytest.mark.parametrize("parallel", [1, 2])
def test_same_reference_restart_preserves_its_prior_unit_release(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue, parallel: int
) -> None:
    fake_pueue.groups["normal"] = parallel
    launch = write_launch(tmp_path, pool="normal")
    task_id = fake_pueue.add(
        group="normal",
        label="fixture:check",
        command=("agentctl-run", str(launch)),
        working_directory=tmp_path,
    )
    unit = unit_for(launch, "normal")
    fake_systemd.active((unit, described("normal", task_id)))

    assert main([str(launch)]) == 0
    assert [call for call in fake_systemd.systemctl_calls() if "stop" in call] == [
        ["systemctl", "--user", "stop", unit],
        ["systemctl", "--user", "stop", unit],
    ]


CONNECT_REFUSED = (
    "Failed to connect to user scope bus via local transport: Connection refused\n"
)


def refusing_startup_client(
    fake: FakeSystemd, failures: int, *, exit_status: int = 0
) -> Path:
    runner = fake.root / "bin/systemd-run"
    delegate = runner.with_name("systemd-run-delegate")
    runner.rename(delegate)
    counter = fake.root / "startup-attempts"
    fake.show.write_text("LoadState=not-found\nControlGroup=\n")
    result = "success" if exit_status == 0 else "exit-code"
    state = (
        "ActiveState=active\nSubState=exited"
        if exit_status == 0
        else "ActiveState=failed"
    )
    terminal = f"LoadState=loaded\nControlGroup=\n{state}\nResult={result}\nExecMainStatus={exit_status}\nExecMainCode=exited\n"
    runner.write_text(
        f"#!{sys.executable}\n"
        "import os,sys\nfrom pathlib import Path\n"
        f"counter=Path({str(counter)!r})\n"
        "n=int(counter.read_text())+1 if counter.exists() else 1\n"
        "counter.write_text(str(n))\n"
        f"if n <= {failures}:\n sys.stderr.write({CONNECT_REFUSED!r});sys.exit(1)\n"
        f"Path({str(fake.show)!r}).write_text({terminal!r})\n"
        f"os.execv({str(delegate)!r},[{str(delegate)!r},*sys.argv[1:]])\n"
    )
    runner.chmod(0o755)
    return counter


def test_startup_connection_refusal_recovers_without_duplicate_payload(
    tmp_path: Path,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
) -> None:
    attempts = refusing_startup_client(fake_systemd, 2)
    payload = tmp_path / "payload-runs"
    launch = write_launch(
        tmp_path,
        pool="normal",
        argv=[
            sys.executable,
            "-c",
            "import sys;open(sys.argv[1], 'a').write('run\\n')",
            str(payload),
        ],
    )
    assert main([str(launch)]) == 0
    assert attempts.read_text() == "3"
    assert payload.read_text() == "run\n"
    assert CONNECT_REFUSED in log_of(tmp_path)
    assert outcome_of(tmp_path)["outcome"] == "success"


def test_startup_connection_outage_is_bounded_without_resubmission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_systemd: FakeSystemd,
) -> None:
    attempts = refusing_startup_client(fake_systemd, 100)
    marker = cancel_marker_for(tmp_path / "job-a.log")
    (tmp_path / "job-a.attempts").mkdir()
    clock = [0.0]
    monkeypatch.setattr(run_module, "BUS_CONNECT_RETRY_SECONDS", 1, raising=False)
    monkeypatch.setattr(run_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        run_module.time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay)
    )
    monkeypatch.setattr(run_module, "_unit_snapshot", lambda _unit: None)
    with (tmp_path / "startup.log").open("wb") as log:
        client = run_module._start_service(
            ["systemd-run", "--user", "--unit=fixture.service", "--", "true"],
            marker,
            1,
            log,
        )
    assert client is not None and client.returncode == 1
    assert clock[0] >= 1
    assert attempts.read_text() == "1"
    assert CONNECT_REFUSED in (tmp_path / "startup.log").read_text()


def test_startup_connection_wait_releases_cancellation_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_systemd: FakeSystemd,
) -> None:
    attempts = refusing_startup_client(fake_systemd, 100)
    marker = cancel_marker_for(tmp_path / "job-a.log")
    root = tmp_path / "job-a.attempts"
    root.mkdir()

    def cancel(_delay):
        with (root / ".allocation.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            marker.write_text(json.dumps({"attempt": 1}))

    monkeypatch.setattr(run_module.time, "sleep", cancel)
    monkeypatch.setattr(run_module, "_unit_snapshot", lambda _unit: None)
    with (tmp_path / "startup.log").open("wb") as log:
        client = run_module._start_service(
            ["systemd-run", "--user", "--unit=fixture.service", "--", "true"],
            marker,
            1,
            log,
        )
    assert client is None
    assert attempts.read_text() == "1"
    assert json.loads(marker.read_text()) == {"attempt": 1}


def test_real_lost_startup_ack_waits_without_resubmitting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_pueue: FakePueue,
) -> None:
    user_manager()
    monkeypatch.setenv("PUEUE_GROUP", "fixture")
    payload = tmp_path / "payload-runs"
    launch = write_launch(
        tmp_path,
        argv=[
            sys.executable,
            "-c",
            "import sys,time;time.sleep(.2);open(sys.argv[1], 'a').write('run\\n')",
            str(payload),
        ],
    )
    original = run_module._start_service
    calls = []

    def lost_ack(*args, **kwargs):
        client = original(*args, **kwargs)
        assert client is not None and client.returncode == 0
        calls.append(client)
        return subprocess.CompletedProcess(client.args, 1)

    monkeypatch.setattr(run_module, "_start_service", lost_ack)
    assert main([str(launch)]) == 0
    assert payload.read_text() == "run\n"
    assert len(calls) == 1
    assert outcome_of(tmp_path)["outcome"] == "success"


def test_startup_connection_does_not_resubmit_an_observed_loaded_unit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_systemd: FakeSystemd,
) -> None:
    attempts = refusing_startup_client(fake_systemd, 100)
    marker = cancel_marker_for(tmp_path / "job-a.log")
    (tmp_path / "job-a.attempts").mkdir()
    monkeypatch.setattr(run_module.time, "sleep", lambda _delay: None)
    monkeypatch.setattr(
        run_module,
        "_unit_snapshot",
        lambda _unit: {"LoadState": "loaded", "ActiveState": "active"},
    )
    with (tmp_path / "startup.log").open("wb") as log:
        client = run_module._start_service(
            ["systemd-run", "--user", "--unit=fixture.service", "--", "true"],
            marker,
            1,
            log,
        )
    assert client is not None and client.returncode == 1
    assert attempts.read_text() == "1"


@pytest.mark.parametrize(
    "diagnostic",
    [
        "Failed to start transient service unit: Connection reset by peer\n",
        CONNECT_REFUSED + "another diagnostic\n",
        "Failed to connect to user scope bus via local transport: Operation not permitted\n",
    ],
)
def test_startup_connection_does_not_retry_other_client_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_systemd: FakeSystemd,
    diagnostic: str,
) -> None:
    attempts = refusing_startup_client(fake_systemd, 1)
    runner = fake_systemd.root / "bin/systemd-run"
    runner.write_text(
        runner.read_text().replace(repr(CONNECT_REFUSED), repr(diagnostic))
    )
    marker = cancel_marker_for(tmp_path / "job-a.log")
    (tmp_path / "job-a.attempts").mkdir()
    monkeypatch.setattr(
        run_module, "_unit_snapshot", lambda _unit: {"LoadState": "not-found"}
    )
    with (tmp_path / "startup.log").open("wb") as log:
        client = run_module._start_service(
            ["systemd-run", "--user", "--unit=fixture.service", "--", "true"],
            marker,
            1,
            log,
        )
    assert client is not None and client.returncode == 1
    assert attempts.read_text() == "1"
    assert diagnostic in (tmp_path / "startup.log").read_text()


def test_startup_connection_payload_stderr_cannot_trigger_retry(
    tmp_path: Path,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
) -> None:
    attempts = refusing_startup_client(fake_systemd, 0, exit_status=1)
    launch = write_launch(
        tmp_path,
        pool="normal",
        argv=[
            sys.executable,
            "-c",
            "import sys;sys.stderr.write(sys.argv[1]);sys.exit(1)",
            CONNECT_REFUSED,
        ],
    )
    assert main([str(launch)]) == 1
    assert attempts.read_text() == "1"
    assert outcome_of(tmp_path)["outcome"] == "failed"
    assert CONNECT_REFUSED in log_of(tmp_path)


def test_lost_startup_ack_retains_already_observed_terminal_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
) -> None:
    launch = write_launch(tmp_path, pool="normal")
    original = run_module._start_service

    def lost_ack(*args, **kwargs):
        client = original(*args, **kwargs)
        assert client is not None and client.returncode == 0
        return subprocess.CompletedProcess(client.args, 1)

    def no_second_observation(*_args):
        raise AssertionError("a confirmed terminal result must not be discarded")

    monkeypatch.setattr(run_module, "_start_service", lost_ack)
    monkeypatch.setattr(run_module, "_wait_for_unit", no_second_observation)
    assert main([str(launch)]) == 0
    assert outcome_of(tmp_path)["outcome"] == "success"


@pytest.mark.parametrize("accepted", (True, False))
def test_a_startup_error_is_a_refusal_only_when_no_unit_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
    accepted: bool,
) -> None:
    """The wrapper fails around startup, before or after systemd took the unit.

    A refusal says the command never ran, so it may be launched again. A unit
    systemd accepted is observed to its own end instead.
    """
    launch = write_launch(tmp_path, pool="normal", argv=["sh", "-c", "echo ran"])
    original = run_module._start_service

    def broken(*args, **kwargs):
        if accepted:
            original(*args, **kwargs)
            fake_systemd.terminal(ExecMainStatus="7", Result="exit-code")
        else:
            fake_systemd.show.write_text("LoadState=not-found\n")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(run_module, "_start_service", broken)
    expected = (7, "failed") if accepted else (REFUSED_EXIT_CODE, "refused")
    assert main([str(launch)]) == expected[0]
    assert ("ran" in log_of(tmp_path).splitlines()) is accepted
    outcome = outcome_of(tmp_path)
    assert (outcome["exit_code"], outcome["outcome"]) == expected
    finished = [e for e in events(tmp_path) if e["phase"] == "finished"]
    assert [e["outcome"] for e in finished] == [expected[1]]


def test_a_line_the_disk_refuses_goes_to_the_job_output(
    capfd: pytest.CaptureFixture[str],
) -> None:
    with open("/dev/full", "ab", buffering=0) as log:
        run_module._note(log, "killed: out of memory")
    assert "killed: out of memory" in capfd.readouterr().err


def test_startup_default_status_does_not_prove_execution():
    properties = {
        "LoadState": "loaded",
        "ActiveState": "inactive",
        "Job": "",
        "Result": "success",
        "ExecMainStatus": "0",
        "ExecMainCode": "0",
    }
    assert run_module._classify(False, properties) == (
        run_module.Outcome.VANISHED,
        VANISHED_EXIT_CODE,
    )


def test_pending_start_job_is_not_terminal():
    properties = {
        "LoadState": "loaded",
        "ActiveState": "inactive",
        "Job": "17",
        "Result": "success",
        "ExecMainStatus": "0",
        "ExecMainCode": "0",
    }
    assert not run_module._unit_is_terminal(properties)


@pytest.mark.parametrize("kind", ["directory", "symlink", "file"])
def test_a_preexisting_scratch_entrance_is_preserved_and_refused(
    tmp_path, monkeypatch, kind
):
    monkeypatch.setenv("AGENTCTL_NVME_SCRATCH_ROOT", str(tmp_path / "scratch-root"))
    root = tmp_path / "scratch-root"
    root.mkdir()
    scratch = root / "job-a"
    retained = tmp_path / "retained"
    retained.mkdir()
    evidence = retained / "keep"
    evidence.write_text("recoverable previous work")
    if kind == "directory":
        scratch.mkdir()
        evidence = scratch / "keep"
        evidence.write_text("recoverable previous work")
    elif kind == "symlink":
        scratch.symlink_to(retained, target_is_directory=True)
    else:
        scratch.write_text("existing file")
    before = scratch.lstat()
    command_marker = tmp_path / "command-ran"
    launch = write_launch(
        tmp_path,
        argv=["sh", "-c", 'touch "$1"', "fixture", str(command_marker)],
        scratch={"kind": "nvme", "path": str(scratch)},
    )
    assert main([str(launch)]) == REFUSED_EXIT_CODE
    assert not command_marker.exists()
    after = scratch.lstat()
    assert (after.st_dev, after.st_ino, after.st_mode) == (
        before.st_dev,
        before.st_ino,
        before.st_mode,
    )
    assert evidence.read_text() == "recoverable previous work"
    if kind == "symlink":
        assert scratch.is_symlink() and scratch.readlink() == retained
    if kind == "file":
        assert scratch.read_text() == "existing file"
    assert outcome_of(tmp_path)["outcome"] == "refused"


@pytest.mark.parametrize("missing_command", [False, True])
def test_scratch_cleanup_failure_is_reported_without_hiding_command_status(
    tmp_path, monkeypatch, missing_command
):
    import errno

    monkeypatch.setenv("AGENTCTL_NVME_SCRATCH_ROOT", str(tmp_path / "scratch-root"))
    scratch = tmp_path / "scratch-root" / "job-a"

    def denied(path):
        assert path == scratch
        raise PermissionError(errno.EACCES, "denied", "private-child-name")

    monkeypatch.setattr(run_module.shutil, "rmtree", denied)
    launch = write_launch(
        tmp_path,
        argv=(
            ["agentctl-no-such-command"] if missing_command else ["sh", "-c", "exit 7"]
        ),
        scratch={"kind": "nvme", "path": str(scratch)},
    )
    expected = REFUSED_EXIT_CODE if missing_command else 7
    assert main([str(launch)]) == expected
    outcome = outcome_of(tmp_path)
    assert outcome["exit_code"] == expected
    assert outcome["scratch"]["cleanup_error"] == "PermissionError (errno 13)"
    assert outcome["scratch"]["path"] == str(scratch)
    assert scratch.is_dir()
    assert "private-child-name" not in json.dumps(outcome)


def _git(path: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *arguments],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        },
    ).stdout.strip()


def test_content_tree_sees_untracked_files_and_leaves_the_index_alone(
    tmp_path: Path,
) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("ignored.txt\n")
    (tmp_path / "tracked.txt").write_text("one\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    index = (tmp_path / ".git" / "index").read_bytes()

    (tmp_path / "untracked.txt").write_text("new\n")
    first = run_module.content_tree(tmp_path)
    (tmp_path / "ignored.txt").write_text("not identity\n")
    assert run_module.content_tree(tmp_path) == first
    (tmp_path / "untracked.txt").write_text("changed\n")
    second = run_module.content_tree(tmp_path)

    assert first and second and first != second
    assert first != _git(tmp_path, "rev-parse", "HEAD^{tree}")
    assert (tmp_path / ".git" / "index").read_bytes() == index
    assert _git(tmp_path, "status", "--porcelain") == "?? untracked.txt"


def test_dirty_endpoints_with_different_content_are_changed() -> None:
    start = {
        "status": "observed",
        "head": "h",
        "tree": "t",
        "dirty": True,
        "content_tree": "a",
    }
    assert run_module.execution_receipt(start, start)["binding"] == (
        "unchanged_endpoints"
    )
    changed = run_module.execution_receipt(start, {**start, "content_tree": "b"})
    assert changed["binding"] == "changed"


def test_previous_unit_is_stopped_before_existing_scratch_is_refused(
    tmp_path, monkeypatch, fake_systemd
):
    root = tmp_path / "scratch"
    monkeypatch.setenv("AGENTCTL_NVME_SCRATCH_ROOT", str(root))
    scratch = root / "job-a"
    scratch.mkdir(parents=True)
    original = scratch / "original"
    original.write_text("previous job bytes")
    launch = write_launch(
        tmp_path, pool="normal", scratch={"kind": "nvme", "path": str(scratch)}
    )
    unit = unit_for(launch, "normal")

    assert main([str(launch)]) == REFUSED_EXIT_CODE
    assert [call for call in fake_systemd.systemctl_calls() if "stop" in call] == [
        ["systemctl", "--user", "stop", unit]
    ]
    assert original.read_text() == "previous job bytes"
    assert fake_systemd.run_argv() == []


@pytest.mark.parametrize(
    ("environment", "expected"),
    [({}, []), ({"CARGO_BUILD_JOBS": "2"}, ["--setenv=CARGO_BUILD_JOBS=2"])],
    ids=["default", "declared"],
)
def test_only_declared_limits_and_cargo_parallelism(
    tmp_path: Path,
    fake_systemd: FakeSystemd,
    fake_pueue: FakePueue,
    environment: dict[str, str],
    expected: list[str],
) -> None:
    launch = write_launch(
        tmp_path,
        pool="compile",
        environment={"PATH": os.environ["PATH"], **environment},
    )

    assert main([str(launch)]) == 0

    settings = [a for a in fake_systemd.run_argv() if a.startswith("--setenv=CARGO")]
    assert settings == expected
    argv = fake_systemd.run_argv()
    assert "MemorySwapMax=0" not in argv
    assert not any(a.startswith("MemoryMax=") for a in argv)


def test_a_yielding_job_hands_its_share_to_jobs_it_starts(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    fake_pueue.groups["codex"] = 1
    launch = write_launch(tmp_path, pool="codex")

    assert main([str(launch)]) == 0

    assert "--setenv=AGENTCTL_MEASURE_SHARE=1" in fake_systemd.run_argv()


def test_a_job_started_inside_a_live_share_passes_a_waiting_measurement(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    """Its parent's share keeps measurements out; taking the gate would deadlock it."""
    import threading

    from agentctl import exclusion

    fake_pueue.groups["bulk"] = 1
    launch = write_launch(tmp_path, pool="bulk", inside_measure_share=True)
    with exclusion.held("yields", cancelled=lambda: False, announce=print):
        waiting = threading.Thread(
            target=lambda: exclusion.held(
                "exclusive", cancelled=lambda: False, announce=print, poll_seconds=0.01
            ).__enter__(),
            daemon=True,
        )
        waiting.start()
        time.sleep(0.1)
        assert main([str(launch)]) == 0
    assert "waiting for a measurement" not in log_of(tmp_path)


def _git_fixture(path: Path, *arguments: str) -> str:
    return subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            *arguments,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def integration_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A shared writing checkout with a build-output directory Git ignores."""
    from agentctl import worktrees

    origin = tmp_path / "integration"
    origin.mkdir()
    _git_fixture(origin, "init", "-q", "-b", "master")
    (origin / ".gitignore").write_text("target/\n")
    (origin / "pkg").mkdir()
    (origin / "pkg" / "value").write_text("committed\n")
    _git_fixture(origin, "add", "-A")
    _git_fixture(origin, "commit", "-q", "-m", "base")
    monkeypatch.setenv("AGENTCTL_VERIFY_ROOT", str(tmp_path / "verify"))
    monkeypatch.setattr(worktrees, "_lock_directory", lambda: tmp_path / "locks")
    return origin


def _snapshot_launch(tmp_path: Path, origin: Path, argv: list[str]) -> Path:
    from agentctl import snapshots

    snapshot = snapshots.capture(origin / "pkg")
    (tmp_path / "job-a.log").unlink(missing_ok=True)
    for stale in tmp_path.glob("job-a*"):
        if stale.is_dir():
            shutil.rmtree(stale)
        else:
            stale.unlink()
    return write_launch(
        tmp_path,
        argv=argv,
        working_directory=str(origin / "pkg"),
        source_snapshot=snapshot,
    )


def test_snapshot_job_keeps_exact_source_while_the_checkout_is_edited(
    tmp_path: Path, integration_checkout: Path
) -> None:
    origin = integration_checkout
    # Uncommitted and untracked work belongs to the requested source.
    (origin / "pkg" / "value").write_text("requested\n")
    (origin / "pkg" / "new").write_text("untracked\n")
    status_before = _git_fixture(origin, "status", "--porcelain=v1")
    launch = _snapshot_launch(
        tmp_path,
        origin,
        [
            "sh",
            "-c",
            'cat value new > "$TMPDIR/../seen"; mkdir -p ../target; echo kept > ../target/cache',
        ],
    )
    # The capture changed nothing the writer owns.
    assert _git_fixture(origin, "status", "--porcelain=v1") == status_before
    snapshot = json.loads(launch.read_text())["source_snapshot"]
    # Another worker edits the checkout after the request.
    (origin / "pkg" / "value").write_text("later edit\n")

    assert main([str(launch)]) == 0
    receipt = outcome_of(tmp_path)["execution_receipt"]
    assert receipt["binding"] == "snapshot"
    assert receipt["snapshot"]["tree"] == snapshot["tree"]
    assert receipt["start"]["tree"] == receipt["end"]["tree"] == snapshot["tree"]
    assert (tmp_path / "nvme" / "seen").read_text() == "requested\nuntracked\n"
    (cache,) = (tmp_path / "verify").glob("fixture-verify-*/target/cache")
    checkout = cache.parent.parent
    assert (checkout / "target" / "cache").read_text() == "kept\n"
    # The writer's edits are untouched.
    assert (origin / "pkg" / "value").read_text() == "later edit\n"

    # A later revision reuses the checkout and its ignored build output; a
    # failure is a failure bound to its own exact tree.
    _git_fixture(origin, "add", "-A")
    _git_fixture(origin, "commit", "-q", "-m", "next")
    launch = _snapshot_launch(tmp_path, origin, ["sh", "-c", "grep -q requested value"])
    later = json.loads(launch.read_text())["source_snapshot"]
    assert main([str(launch)]) != 0
    outcome = outcome_of(tmp_path)
    assert outcome["outcome"] == "failed"
    assert outcome["execution_receipt"]["binding"] == "snapshot"
    assert (
        outcome["execution_receipt"]["snapshot"]["tree"]
        == later["tree"]
        != snapshot["tree"]
    )
    assert (checkout / "target" / "cache").read_text() == "kept\n"
    assert not (checkout / "pkg" / "new").exists() or later["tree"] != snapshot["tree"]
    worktree_list = _git_fixture(origin, "worktree", "list", "--porcelain")
    assert f"worktree {checkout}" in worktree_list and "locked" in worktree_list


def test_snapshot_job_that_changes_its_own_source_is_not_bound(
    tmp_path: Path, integration_checkout: Path
) -> None:
    launch = _snapshot_launch(
        tmp_path, integration_checkout, ["sh", "-c", "echo x >> value"]
    )
    assert main([str(launch)]) == 0
    outcome = outcome_of(tmp_path)
    assert outcome["outcome"] == "success"
    assert outcome["execution_receipt"]["binding"] == "changed"

    # The next job gets a clean checkout of its own snapshot again.
    launch = _snapshot_launch(
        tmp_path, integration_checkout, ["sh", "-c", 'test "$(cat value)" = committed']
    )
    assert main([str(launch)]) == 0
    assert outcome_of(tmp_path)["execution_receipt"]["binding"] == "snapshot"


def test_the_job_after_a_killed_one_starts_clean_and_says_so(
    tmp_path: Path, integration_checkout: Path
) -> None:
    (integration_checkout / ".gitignore").write_text("/.cargo/local.toml\n")
    # The wrapper dies with its command, so nothing after the kill can clean up.
    launch = _snapshot_launch(
        tmp_path,
        integration_checkout,
        [
            "sh",
            "-c",
            "mkdir ../.cargo; echo linked > ../.cargo/local.toml; "
            "echo linked > value; echo linked > new; kill -9 $PPID",
        ],
    )
    killed = subprocess.run(
        [sys.executable, "-m", "agentctl.run", str(launch)],
        cwd=Path(__file__).parent,
        check=False,
    )
    assert killed.returncode == -signal.SIGKILL
    # Real jobs have their own IDs; this one reuses the killed one's scratch.
    shutil.rmtree(tmp_path / "nvme" / "job-a")

    look = ["sh", "-c", "test ! -e ../.cargo/local.toml && cat value; ls"]
    launch = _snapshot_launch(tmp_path, integration_checkout, look)
    assert main([str(launch)]) == 0
    assert outcome_of(tmp_path)["execution_receipt"]["binding"] == "snapshot"
    note = log_of(tmp_path).splitlines()[0]
    assert "an earlier job left pkg/value, .cargo/local.toml, " in note
    assert "pkg/new" in note

    # A checkout left as it was found is not worth a line.
    launch = _snapshot_launch(tmp_path, integration_checkout, look)
    assert main([str(launch)]) == 0
    assert "an earlier job left" not in log_of(tmp_path)


def test_snapshot_edits_prefer_the_same_idle_target(
    tmp_path: Path, integration_checkout: Path
) -> None:
    from agentctl import snapshots

    (integration_checkout / ".gitignore").write_text(
        "target/\n/.cargo/local.toml\n/.cargo/common-link*.lock\n"
    )
    cargo = integration_checkout / ".cargo"
    cargo.mkdir()
    (cargo / "config.toml").write_text("# tracked\n")
    (cargo / "local.toml").write_text("# writer\n")
    launch = json.loads(
        _snapshot_launch(tmp_path, integration_checkout, ["true"]).read_text()
    )
    root = tmp_path / "verify"
    with snapshots.checked_out(launch, root) as (first, _):
        for name in ("local.toml", "common-link.lock", "common-link.fuzz.lock"):
            (first.parent / ".cargo" / name).write_text("interrupted link")
        # The link's own directory ignores itself, as link-common writes it.
        (first.parent / ".cargo" / "common-link" / "0").mkdir(parents=True)
        (first.parent / ".cargo" / "common-link" / ".gitignore").write_text("*\n")
        (first.parent / "target").mkdir()
        (first.parent / "target" / "cached").touch()
    (integration_checkout / "pkg" / "value").write_text("new edit\n")
    launch["source_snapshot"] = snapshots.capture(integration_checkout / "pkg")
    with snapshots.checked_out({**launch, "job_id": "job-b"}, root) as (second, _):
        assert second == first
        assert (second / "value").read_text() == "new edit\n"
        assert (second.parent / "target" / "cached").exists()
        assert {p.name for p in (second.parent / ".cargo").iterdir()} == {"config.toml"}
        assert (cargo / "local.toml").read_text() == "# writer\n"


def test_snapshot_retry_prefers_the_slot_that_ran_the_tree(
    tmp_path, integration_checkout
):
    from agentctl import snapshots

    launch = json.loads(
        _snapshot_launch(tmp_path, integration_checkout, ["true"]).read_text()
    )
    root = tmp_path / "verify"
    with snapshots.checked_out(launch, root) as (first, _):
        (integration_checkout / "pkg" / "value").write_text("spilled edit")
        launch["source_snapshot"] = snapshots.capture(integration_checkout / "pkg")
        with snapshots.checked_out(launch, root) as (spill, _):
            assert first != spill
            (spill / "value").write_text("stale output")
    with snapshots.checked_out(launch, root) as (retry, _):
        assert retry == spill
        assert (retry / "value").read_text() == "spilled edit"


def test_snapshots_with_the_same_git_pins_share_a_slot(tmp_path, integration_checkout):
    """Branches on two pins must not take turns in one target."""
    from agentctl import snapshots

    lock = integration_checkout / "Cargo.lock"

    def launch(pin, edit):
        lock.write_text(f'[[package]]\nsource = "git+https://example.org#{pin}"\n')
        (integration_checkout / "pkg" / "value").write_text(edit)
        launch = _snapshot_launch(tmp_path, integration_checkout, ["true"])
        return json.loads(launch.read_text())

    root = tmp_path / "verify"
    old, new = launch("old", "one"), launch("new", "two")
    with snapshots.checked_out(old, root) as (first, _):
        with snapshots.checked_out(new, root) as (second, _):
            assert first != second
    for round in ("three", "four"):
        for pin, slot in (("old", first), ("new", second)):
            with snapshots.checked_out(launch(pin, round), root) as (chosen, _):
                assert chosen == slot


def test_snapshot_slots_are_held_exclusively(
    tmp_path: Path, integration_checkout: Path
) -> None:
    from agentctl import snapshots

    launch = json.loads(
        _snapshot_launch(tmp_path, integration_checkout, ["true"]).read_text()
    )
    root = tmp_path / "verify"
    with snapshots.checked_out(launch, root) as (first, _):
        with snapshots.checked_out({**launch, "job_id": "job-b"}, root) as (second, _):
            assert first.parent != second.parent
            assert {first.parent.name, second.parent.name} == {
                "fixture-verify-0",
                "fixture-verify-1",
            }


def test_an_oom_is_final_and_units_never_swap(
    tmp_path, fake_systemd, fake_pueue, monkeypatch
):
    # No budget and no retry at a higher limit: the job ends at its OOM.
    from agentctl import resources

    location = Path(os.environ["AGENTCTL_CONFIG"])
    data = json.loads(location.read_text())
    data.update(event_spool=str(tmp_path / "events.jsonl"))
    location.write_text(json.dumps(data))
    monkeypatch.setattr(
        resources, "histories", lambda *args: {"check": resources.History((64,), (10,))}
    )
    fake_systemd.terminal(
        Result="oom-kill",
        ExecMainCode="killed",
        ExecMainStatus="9",
        MemoryPeak=str(128 * 2**20),
        CPUUsageNSec="123456789",
        IOReadBytes="0",
        IOWriteBytes=str(2**64 - 1),
    )
    launch = write_launch(
        tmp_path, pool="normal", argv=["sh", "-c", f"echo started >> {tmp_path}/calls"]
    )
    assert main([str(launch)]) == OUT_OF_MEMORY_EXIT_CODE
    assert (tmp_path / "calls").read_text().splitlines() == ["started"]
    receipt = outcome_of(tmp_path)
    assert receipt["cpu_usage_nsec"] == 123456789
    assert receipt["io_read_bytes"] == 0
    assert "io_write_bytes" not in receipt
    argv = fake_systemd.run_argv()
    # A 10 s history does not shorten the caller's 30 s deadline.
    assert "RuntimeMaxSec=30" in argv and "MemorySwapMax=0" not in argv
    assert not any(a.startswith(("MemoryMax=", "MemoryHigh=")) for a in argv)


@pytest.mark.parametrize(
    "project,operation,private",
    [
        ("fixture", "gate_check", True),
        ("test_project", "focused", True),
        ("test_project", "exec", False),
        ("fixture", "focused", False),
    ],
)
def test_ephemeral_databases_and_disk_targets(
    tmp_path, fake_systemd, fake_pueue, project, operation, private
):
    launch = write_launch(
        tmp_path,
        pool="normal",
        project_id=project,
        operation=operation,
        argv=["sh", "-c", 'printf "%s %s" "$DEVKIT_SCRATCH" "$AGENTCTL_SCRATCH"'],
    )
    assert main([str(launch)]) == 0
    assert (
        "TemporaryFileSystem=/dev/shm:mode=1777" in fake_systemd.run_argv()
    ) == private
    transient, disk = log_of(tmp_path).split()
    assert transient == ("/dev/shm" if private else disk)
    assert Path(disk).is_relative_to(tmp_path)


def test_measurement_only_considers_admitted_units(monkeypatch, config):
    from dataclasses import replace

    from agentctl import run

    host = replace(
        config, pool_measurement={"work": "yields", "service": "independent"}
    )
    monkeypatch.setattr(run.time, "monotonic", lambda: 1300)

    def ends(*durations):
        def show(*args):
            assert args[-1] == "agentctl-work-*.service"
            return "\n\n".join(
                f"RuntimeMaxUSec={duration}\nExecMainStartTimestampMonotonic=100000000"
                for duration in durations
            )

        monkeypatch.setattr(run, "_systemctl", show)
        return run._running_work_drains_in(host)

    # Units started at 100 s; now is 1300 s.
    assert ends() == 0
    assert ends("49min 59s") == 1799
    assert ends("49min 59s", "50min 1s") is None
    assert ends("infinity") is None


def test_bounded_probe_overlaps_exclusive_run(
    tmp_path: Path, fake_systemd: FakeSystemd, fake_pueue: FakePueue
) -> None:
    from agentctl import exclusion

    launch = write_launch(tmp_path, pool="disposable", operation="shell")
    with exclusion.held("exclusive", cancelled=lambda: False, announce=print):
        assert main([str(launch)]) == 0
    assert "RuntimeMaxSec=30" in fake_systemd.run_argv()
    assert outcome_of(tmp_path)["measurement_role"] == "independent"
    result = outcome_of(tmp_path)
    assert all(n >= 0 for n in result["host_stall_usec"].values())
    assert result["exclusion_seconds"] >= 0
    assert result["preparation_seconds"] >= 0
    assert (
        abs(
            result["admission_seconds"]
            - result["exclusion_seconds"]
            - result["preparation_seconds"]
        )
        < 2e-6
    )


def test_short_job_estimate_uses_only_complete_advisory_samples(
    tmp_path, fake_systemd, fake_pueue, monkeypatch
):
    from agentctl import exclusion, resources

    fake_pueue.groups["bulk"] = 1
    launch = write_launch(tmp_path, pool="bulk")
    original = exclusion.held
    estimates = []

    def interrupted(config, project, operations, *, advisory=False):
        assert advisory
        return {key: resources.History(incomplete=True) for key in operations}

    def observe(role, **kwargs):
        estimates.append(kwargs["expected_seconds"]())
        return original(role, **kwargs)

    monkeypatch.setattr(resources, "histories", interrupted)
    monkeypatch.setattr(exclusion, "held", observe)
    assert main([str(launch)]) == 0
    assert estimates == [0]
