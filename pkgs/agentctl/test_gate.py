import json
import os
import subprocess
import sys
from pathlib import Path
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
    return SimpleNamespace(
        project=str(project_root), commit=commit, base=None, fresh=False
    )


def fake_shell(tmp_path, monkeypatch, cargo):
    """`nix develop` that, like the real one, starts the command with only
    the kept variables (and the fixture's TEST_ ones), and a `cargo` that
    runs `cargo`, a shell script body."""
    bin = tmp_path / "bin"
    bin.mkdir()
    (bin / "nix").write_text(f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
prefix = ["develop", "--no-update-lock-file", "--no-write-lock-file", "--ignore-environment"]
if args[:4] != prefix:
    sys.exit(32)
args = args[4:]
kept = {{"PATH": os.environ["PATH"]}}
kept.update((k, v) for k, v in os.environ.items() if k.startswith("TEST_"))
while args[0] == "--keep":
    if args[1] in os.environ:
        kept[args[1]] = os.environ[args[1]]
    args = args[2:]
if args[:2] != [".", "--command"]:
    sys.exit(32)
os.execvpe(args[2], args[2:], kept)
""")
    (bin / "cargo").write_text("#!/bin/sh\nset -eu\n" + cargo)
    for name in ("nix", "cargo"):
        (bin / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(bin) + ":" + os.environ["PATH"])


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
    receipt = (
        config.state_dir / "gates" / "sinex" / proposal.commit / "receipt-v3-full.json"
    )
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
    fake_shell(
        tmp_path,
        monkeypatch,
        f"""test "$(cat marker)" = committed && test ! -e untracked || exit 31
test "$*" = "run --locked -p xtask -- check" || exit 32
test "$DEVKIT_SCRATCH" = "/dev/shm"
test "$CARGO_TARGET_DIR" = "$AGENTCTL_SCRATCH/target"
test "$SCCACHE_CLIENT" = "/fixture/client"
test "$SCCACHE_DIR" = "/fixture/cache"
test "$SCCACHE_SERVER_UDS" = "/fixture/socket"
test -z "${{RUSTC_WRAPPER:-}}"
touch "$DEVKIT_JUNIT_DIR/results.xml"
exit {code}
""",
    )
    monkeypatch.setenv("AGENTCTL_SCRATCH", str(tmp_path))
    monkeypatch.setenv("AGENTCTL_JOB_ID", "fixture")
    monkeypatch.setenv("DEVKIT_SCRATCH", "/dev/shm")
    monkeypatch.setenv("SCCACHE_CLIENT", "/fixture/client")
    monkeypatch.setenv("SCCACHE_DIR", "/fixture/cache")
    monkeypatch.setenv("SCCACHE_SERVER_UDS", "/fixture/socket")
    monkeypatch.setenv("RUSTC_WRAPPER", "/untrusted")
    assert (
        gate_check.check(
            project.root,
            proposal.commit,
            expected["tree"],
            expected["lock_sha256"],
            "",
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
    config.inherited_environment.update(
        SINNIX_CARGO_CACHE_ROOT="/host/cargo",
        SINNIX_GATE_SEEDER="/host/selector",
        SCCACHE_CLIENT="/host/client",
        SCCACHE_DIR="/host/cache",
        RUSTC_WRAPPER="/bad",
    )
    monkeypatch.setenv("SCCACHE_CLIENT", "/caller/client")
    monkeypatch.setenv("SCCACHE_SERVER_UDS", "/caller/socket")

    monkeypatch.setenv("AGENTCTL_GATE_SEEDER", "/caller/selector")
    monkeypatch.setenv("AGENTCTL_GATE_CACHE", "/caller/cache")

    def enqueue(*args, environment, **kwargs):
        if identity["base"]:
            assert environment["AGENTCTL_GATE_SEEDER"] == "/host/selector"
            assert (
                environment["AGENTCTL_GATE_CACHE"]
                == f"/host/cargo/{os.getuid()}/gates/sinex"
            )
        else:
            assert "AGENTCTL_GATE_SEEDER" not in environment
            assert "AGENTCTL_GATE_CACHE" not in environment
        assert environment["SCCACHE_CLIENT"] == "/host/client"
        assert environment["SCCACHE_DIR"] == "/host/cache"
        assert "SCCACHE_SERVER_UDS" not in environment
        assert "RUSTC_WRAPPER" not in environment
        return {"task_id": 1, "job_id": "fixture"}

    monkeypatch.setattr(gate.launch, "enqueue", enqueue)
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
    identity["base"] = proposal.commit
    assert gate.run(config, project, identity, config.state_dir)["outcome"] == expected


@pytest.mark.parametrize(
    "alone,at_base,code,passed_alone,preexisting",
    [
        # Out of time only under the load of the whole selection: the merge
        # base is not needed.
        ("pass", "unused", 0, ["pkg slow"], []),
        ("fail", "fail", 0, [], ["pkg slow"]),
        ("fail", "pass", 100, [], []),
        # A rerun that dies clears nothing.
        ("die", "pass", 100, [], []),
        ("die", "die", 100, [], []),
    ],
)
def test_merge_check_runs_failed_tests_alone_then_at_the_merge_base(
    config,
    proposal,
    tmp_path,
    monkeypatch,
    capfd,
    alone,
    at_base,
    code,
    passed_alone,
    preexisting,
):
    master = subprocess.check_output(
        ["git", "-C", proposal.project, "rev-parse", "HEAD"], text=True
    ).strip()
    project, expected = gate.identity(config, proposal.project, proposal.commit, master)
    assert expected["base"] == master
    fake_shell(
        tmp_path,
        monkeypatch,
        """report() {
  cat > "$DEVKIT_JUNIT_DIR/results.xml" <<XML
<testsuites><testsuite name="pkg"><testcase name="slow">$1</testcase>
<testcase name="ok"/></testsuite></testsuites>
XML
}
case "$*" in
"run --locked -p xtask -- check")
  test "$DEVKIT_TEST_BASE" = "$TEST_BASE" && test "$NEXTEST_RETRIES" = 1 || exit 33
  report "<failure/>"
  exit 100 ;;
"run --locked -p xtask -- test")
  test -z "${DEVKIT_TEST_BASE:-}" || exit 34
  grep -q "<failure/>" "$DEVKIT_TEST_RERUN/results.xml" || exit 34
  head=$(git rev-parse HEAD)
  test "$head" = "$AGENTCTL_CHECKOUT_HEAD" || exit 35
  outcome=$TEST_ALONE
  if test "$head" = "$TEST_BASE"; then outcome=$TEST_AT_BASE; fi
  case "$outcome" in
  pass) report ""; exit 0 ;;
  fail) report "<failure/>"; exit 100 ;;
  die) exit 1 ;;
  esac ;;
esac
exit 32
""",
    )
    monkeypatch.setenv("AGENTCTL_SCRATCH", str(tmp_path))
    monkeypatch.setenv("AGENTCTL_JOB_ID", "fixture")
    monkeypatch.setenv("TEST_BASE", master)
    monkeypatch.setenv("TEST_ALONE", alone)
    monkeypatch.setenv("TEST_AT_BASE", at_base)
    assert (
        gate_check.check(
            project.root,
            proposal.commit,
            expected["tree"],
            expected["lock_sha256"],
            master,
            tmp_path / "reports",
        )
        == code
    )
    result = json.loads(capfd.readouterr().out)
    assert result["exit_code"] == code
    assert result["passed_alone"] == passed_alone
    assert result["preexisting"] == preexisting
    # The merge base runs only for what still fails.
    assert (tmp_path / "reports/fixture-base").exists() == (alone != "pass")


def test_private_dependency_seed(proposal, tmp_path, monkeypatch):
    root = Path(proposal.project)
    lock = root / "Cargo.lock"
    lock.write_text("first")
    git = ["git", "-C", root, "-c", "user.name=Test", "-c", "user.email=t@example.org"]
    subprocess.run([*git, "add", "Cargo.lock"], check=True)
    subprocess.run([*git, "commit", "-qm", "lock"], check=True)
    seeder = tmp_path / "export"
    seeder.write_text(
        f"#!{sys.executable}\nimport shutil, sys\n"
        'shutil.copy(sys.argv[2]+"/unit", sys.argv[3])\nprint(1)\n'
    )
    seeder.chmod(0o700)
    cache = tmp_path / "cache"
    monkeypatch.setenv("AGENTCTL_GATE_CACHE", str(cache))
    monkeypatch.setenv("AGENTCTL_GATE_SEEDER", str(seeder))
    # The test sandbox has no reflinks.
    copy = tmp_path / "cp"
    copy.write_text(
        f"#!{sys.executable}\nimport shutil, sys\nshutil.copytree(*sys.argv[-2:])\n"
    )
    copy.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + ":" + os.environ["PATH"])
    source = tmp_path / "build"
    source.mkdir()
    (source / "unit").write_text("original")
    gate_check.dependency_seed(root, source, publish=True)
    for name in ("first", "second"):
        target = tmp_path / name
        gate_check.dependency_seed(root, target)
        assert (target / "unit").read_text() == "original"
        (target / "unit").write_text("changed")
    lock.write_text("different")
    subprocess.run([*git, "commit", "-qm", "new lock", "--", "Cargo.lock"], check=True)
    cold = tmp_path / "cold"
    gate_check.dependency_seed(root, cold)
    assert not cold.exists()
    seeder.write_text(f"#!{sys.executable}\nraise SystemExit(1)\n")
    gate_check.dependency_seed(root, source, publish=True)
    assert not (cache / "ready").exists()


def test_registry_seed_requires_coordinated_pin(proposal, tmp_path, monkeypatch):
    root = Path(proposal.project)
    git = ["git", "-C", root, "-c", "user.name=Test", "-c", "user.email=t@example.org"]

    def commit(rev, cargo_rev, checksum="same", toolchain="stable"):
        pin = {
            "type": "github",
            "owner": "example",
            "repo": "dep",
            "rev": rev,
            "narHash": rev,
            "lastModified": 1,
        }
        nodes = {"dep": {"flake": False, "locked": pin}, "rust": {"rev": toolchain}}
        (root / "flake.lock").write_text(json.dumps({"nodes": nodes}))
        (root / "Cargo.lock").write_text(
            '[[package]]\nname = "dep"\n'
            f'source = "git+https://github.com/example/dep?branch=main#{cargo_rev}"\n'
            '[[package]]\nname = "other"\nsource = "registry+example"\n'
            f'checksum = "{checksum}"\n'
        )
        subprocess.run([*git, "add", "Cargo.lock", "flake.lock"], check=True)
        subprocess.run([*git, "commit", "-qm", "pin"], check=True)

    seeder = tmp_path / "export"
    seeder.write_text(
        f"#!{sys.executable}\nimport sys, pathlib\n"
        '(pathlib.Path(sys.argv[3]) / "mode").write_text(sys.argv[1])\nprint(1)\n'
    )
    seeder.chmod(0o700)
    monkeypatch.setenv("AGENTCTL_GATE_SEEDER", str(seeder))
    monkeypatch.setenv("AGENTCTL_GATE_CACHE", str(tmp_path / "cache"))
    old, new = "a" * 40, "b" * 40
    commit(old, old)
    gate_check.dependency_seed(root, tmp_path / "build", publish=True)
    target = tmp_path / "target"
    for args in [
        (new, old),
        (old, new),
        (new, new, "different"),
        (new, new, "same", "nightly"),
    ]:
        commit(*args)
        gate_check.dependency_seed(root, target)
        assert not target.exists()
    commit(new, new)
    gate_check.dependency_seed(root, target)
    assert (target / "mode").read_text() == "--seed-registry"
