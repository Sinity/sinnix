import json
import os
import subprocess
from types import SimpleNamespace

import pytest
from agentctl import gate, gate_check


@pytest.fixture
def proposal(project_root):
    descriptor = project_root / ".agentctl/project.toml"
    descriptor.write_text(
        descriptor.read_text().replace('id = "fixture"', 'id = "sinex"')
    )

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-C",
                project_root,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            text=True,
        ).strip()

    git("init", "-q", "-b", "master")
    for name in ("flake.lock", "flake.nix", "marker"):
        (project_root / name).write_text("committed")
    git("add", ".")
    git("commit", "-qm", "initial")
    commit = git(
        "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "unreferenced proposal"
    )
    (project_root / "marker").write_text("dirty")
    (project_root / "untracked").touch()
    return SimpleNamespace(project=str(project_root), commit=commit, fresh=False)


def test_host_signature_and_reuse(config, proposal, monkeypatch):
    calls = []

    def run(config, project, expected, directory):
        calls.append(project.root)
        return dict(
            expected,
            task_id=42,
            job_id="stable",
            outcome="success" if len(calls) == 1 else "failure",
        )

    monkeypatch.setattr(gate, "run", run)
    signed = gate.check(config, proposal)
    assert signed["verified"] and signed["commit"] == proposal.commit
    assert gate.check(config, proposal) == signed and len(calls) == 1
    receipt = config.state_dir / "gates" / "sinex" / proposal.commit / "receipt-v2.json"
    receipt.write_text(json.dumps(dict(signed, signature="invalid")))
    with pytest.raises(gate.job_queries.JobError, match="verification"):
        gate.check(config, proposal)
    proposal.fresh = True
    assert not gate.check(config, proposal)["verified"]
    proposal.fresh = False
    failed = gate.check(config, proposal)
    assert failed["outcome"] == "failure" and not failed["verified"]
    assert len(calls) == 2 and "signature" not in failed
    proposal.fresh = True
    gate.check(config, proposal)
    assert len(calls) == 3


@pytest.mark.parametrize("code", [0, 1])
def test_committed_snapshot(config, proposal, tmp_path, monkeypatch, capfd, code):
    project, expected = gate.identity(config, proposal.project, proposal.commit)
    script = tmp_path / "nix"
    script.write_text(f"""#!/bin/sh
set -eu
test "$(cat marker)" = committed && test ! -e untracked || exit 31
case "$*" in
"develop --no-update-lock-file --no-write-lock-file --ignore-environment "*"--command bash -c "*"gate cargo run --locked --quiet -p xtask -- check") ;;
*) exit 32 ;;
esac
test "$DEVKIT_SCRATCH" = "/dev/shm"
test "$CARGO_TARGET_DIR" = "$AGENTCTL_SCRATCH/target"
touch "$DEVKIT_JUNIT_DIR/results.xml"
echo {code} > "$AGENTCTL_SCRATCH/check.status"
exit {code}
""")
    script.chmod(0o755)
    monkeypatch.setenv("AGENTCTL_SCRATCH", str(tmp_path))
    monkeypatch.setenv("AGENTCTL_JOB_ID", "fixture")
    monkeypatch.setenv("DEVKIT_SCRATCH", "/dev/shm")
    monkeypatch.setenv("PATH", str(tmp_path) + ":" + os.environ["PATH"])
    assert (
        gate_check.check(
            project.root,
            proposal.commit,
            expected["tree"],
            expected["lock_sha256"],
            tmp_path / "reports",
        )
        == code
    )
    assert json.loads(capfd.readouterr().out)["exit_code"] == code
    assert (tmp_path / "reports/fixture/results.xml").exists()
    assert (project.root / "marker").read_text() == "dirty"


@pytest.mark.parametrize(
    "phase,status,code,expected",
    [
        ("succeeded", "success", 0, "success"),
        ("failed", "failed", 1, "failure"),
        ("failed", "timeout", 0, "incomplete"),
        ("succeeded", "success", 1, "incomplete"),
    ],
)
def test_verdict_requires_matching_unit_and_result(
    config, proposal, monkeypatch, phase, status, code, expected
):
    project, identity = gate.identity(config, proposal.project, proposal.commit)
    monkeypatch.setattr(
        gate.launch, "enqueue", lambda *a, **kw: {"task_id": 1, "job_id": "fixture"}
    )
    job = {"phase": phase, "outcome": {"outcome": status, "exit_code": code}}
    monkeypatch.setattr(
        gate.job_queries,
        "observe_wait",
        lambda *a, **kw: SimpleNamespace(task=None, job=job),
    )
    monkeypatch.setattr(
        gate.job_queries,
        "result_view",
        lambda *a: {"value": dict(identity, exit_code=code)},
    )
    record = gate.run(config, project, identity, config.state_dir)
    assert record["outcome"] == expected
    assert (record["task_id"], record["job_id"]) == (1, "fixture")
