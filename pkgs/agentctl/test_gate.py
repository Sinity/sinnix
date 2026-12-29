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
        config.state_dir / "gates" / "sinex" / proposal.commit / "receipt-v4-full.json"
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


def test_a_refused_check_is_not_a_result(config, proposal, monkeypatch):
    """The compile turn never came: the queue may ask again, and nothing says failed."""
    started = []
    monkeypatch.setattr(
        gate.launch,
        "enqueue",
        lambda *a, **kw: started.append(1) or {"task_id": 1, "job_id": "fixture"},
    )
    job = {"phase": "refused", "outcome": {"outcome": "refused", "exit_code": None}}
    monkeypatch.setattr(
        gate.job_queries,
        "observe_wait",
        lambda *a, **kw: SimpleNamespace(task=None, job=job),
    )
    monkeypatch.setattr(gate.job_queries, "result_view", lambda *a: {"value": None})
    for _ in range(2):
        report = gate.check(config, proposal)
        assert (report["outcome"], report["verified"]) == ("incomplete", False)
    assert len(started) == 2
    assert not list((config.state_dir / "gates").rglob("receipt*"))


@pytest.mark.parametrize(
    "alone,at_base,code,passed_alone,preexisting",
    [
        # Out of time only under the load of the whole selection: the merge
        # base is not needed.
        ("pass", "unused", 0, ["pkg slow"], []),
        # A missing declared reader failed validation after the report.
        ("invalid-reader", "unused", 1, [], []),
        ("fail", "fail", 0, [], ["pkg slow"]),
        ("fail", "pass", 100, [], []),
        # A dependency feature selected by another package triggers the failure.
        ("unified", "pass", 100, [], []),
        # The base has no package named "added".
        ("mixed", "fail", 0, ["added fresh"], ["pkg slow"]),
        # A rerun that dies clears nothing.
        ("die", "pass", 100, [], []),
        ("die", "die", 100, [], []),
        # A report alone cannot certify that an isolated run finished.
        ("partial-pass", "pass", 100, [], []),
        ("fail", "partial-fail", 100, [], []),
        ("fail", "inconsistent", 100, [], []),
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
        """test "${CARGO_INCREMENTAL:-}" = 0 || exit 37
report() {
  extra=""
  if test "$TEST_ALONE" = mixed && test "$AGENTCTL_CHECKOUT_HEAD" != "$TEST_BASE"; then
    extra="<testsuite name='added'><testcase name='fresh'>${2:-}</testcase></testsuite>"
  fi
  cat > "$DEVKIT_JUNIT_DIR/results.xml" <<XML
<testsuites>$extra<testsuite name="pkg"><testcase name="slow">$1</testcase>
<testcase name="ok"/></testsuite></testsuites>
XML
}
case "$*" in
"run --locked -p xtask -- check")
  test "$DEVKIT_TEST_BASE" = "$TEST_BASE" && test "$NEXTEST_RETRIES" = 1 || exit 33
  report "<failure/>" "<failure/>"
  if test "$TEST_ALONE" = invalid-reader; then exit 1; fi
  exit 100 ;;
"run --locked -p xtask -- test")
  grep -q "<failure/>" "$DEVKIT_TEST_RERUN/results.xml" || exit 34
  head=$(git rev-parse HEAD)
  test "$head" = "$AGENTCTL_CHECKOUT_HEAD" || exit 35
  outcome=$TEST_ALONE
  if test "$head" = "$TEST_BASE"; then
    test -z "${DEVKIT_TEST_BASE:-}" || exit 34
    if grep -q "name='fresh'><failure/>" "$DEVKIT_TEST_RERUN/results.xml"; then exit 36; fi
    outcome=$TEST_AT_BASE
  elif test "$outcome" = unified && test "${DEVKIT_TEST_BASE:-}" != "$TEST_BASE"; then
    outcome=pass
  fi
  case "$outcome" in
  pass|invalid-reader) report ""; exit 0 ;;
  fail|mixed|unified) report "<failure/>"; exit 100 ;;
  partial-pass) report ""; exit 1 ;;
  partial-fail) report "<failure/>"; exit 1 ;;
  inconsistent) report "<failure/>"; exit 0 ;;
  die) exit 1 ;;
  esac ;;
esac
exit 32
""",
    )
    monkeypatch.setenv("AGENTCTL_SCRATCH", str(tmp_path))
    monkeypatch.setenv("AGENTCTL_JOB_ID", "fixture")
    monkeypatch.setenv("TEST_BASE", master)
    monkeypatch.setenv("CARGO_INCREMENTAL", "1")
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
    assert result["dependencies"] == ["cold: this check has no dependency cache"]
    assert result["exit_code"] == code
    assert result["passed_alone"] == passed_alone
    assert result["preexisting"] == preexisting
    # The merge base runs only for what still fails.
    assert (tmp_path / "reports/fixture-base").exists() == (
        alone not in ("pass", "invalid-reader")
    )


@pytest.fixture
def seeding(proposal, tmp_path, monkeypatch):
    """A repository, a selector that records what it was asked to copy, and
    the cache of a project."""
    root = Path(proposal.project)

    def commit(**files):
        for name, text in files.items():
            path = root / name.replace("__", "/").replace("_", ".")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git = ["git", "-C", root, "-c", "user.name=T", "-c", "user.email=t@example.org"]
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-qm", "change", "--allow-empty"], check=True)

    seeder = tmp_path / "export"
    seeder.write_text(
        f"#!{sys.executable}\nimport shutil, sys\nfrom pathlib import Path\n"
        "mode, source, target, *lock = sys.argv[1:]\n"
        "assert mode == '--seed-dependencies'\n"
        "shutil.copy(source + '/unit', target)\n"
        "Path(target, 'lock').write_text(Path((lock or ['Cargo.lock'])[0]).read_text())\n"
        "print(1)\n"
    )
    seeder.chmod(0o700)
    cache = tmp_path / "cache"
    monkeypatch.setenv("AGENTCTL_GATE_CACHE", str(cache))
    monkeypatch.setenv("AGENTCTL_GATE_SEEDER", str(seeder))
    commit(Cargo_lock="first")
    source = tmp_path / "build"
    source.mkdir()
    (source / "unit").write_text("original")
    saved = gate_check.dependency_seed(root, source, "shell", publish=True)
    assert saved == "saved 1 units"
    return SimpleNamespace(
        root=root, commit=commit, seeder=seeder, cache=cache, source=source
    )


def test_private_dependency_seed(seeding, tmp_path):
    for name in ("first", "second"):
        target = tmp_path / name
        said = gate_check.dependency_seed(seeding.root, target, "shell")
        assert said == "restored 1 units"
        assert (target / "unit").read_text() == "original"
        (target / "unit").write_text("changed")
    # Another lock still gets what it shares with the saved one, which the
    # selector is handed for the comparison.
    seeding.commit(Cargo_lock="second", nix__checks__a_py="a test script")
    other = tmp_path / "other"
    gate_check.dependency_seed(seeding.root, other, "shell")
    assert (other / "lock").read_text() == "first"
    for shell in ("another shell", None):
        cold = tmp_path / "cold"
        said = gate_check.dependency_seed(seeding.root, cold, shell)
        assert said.startswith("cold: ") and "development shell" in said
        assert not cold.exists()


def test_a_later_check_of_the_same_lock_adds_its_units(seeding, tmp_path):
    # The first check may have built only the crates its change affects.
    (seeding.source / "unit").write_text("original and more")
    gate_check.dependency_seed(seeding.root, seeding.source, "shell", publish=True)
    target = tmp_path / "later"
    gate_check.dependency_seed(seeding.root, target, "shell")
    assert (target / "unit").read_text() == "original and more"


def test_an_unfinished_seed_is_never_used(seeding, tmp_path):
    def restored(name):
        target = tmp_path / name / "target"
        target.parent.mkdir()
        said = gate_check.dependency_seed(seeding.root, target, "shell")
        assert said.startswith("cold: ") != target.exists()
        return target.exists()

    works = seeding.seeder.read_text()
    fails = works.replace("print(1)", "raise SystemExit(1)")
    assert restored("before")
    # A copy that breaks off never becomes the target Cargo sees.
    seeding.seeder.write_text(fails)
    assert not restored("broken-copy")
    # Nor does a publication that breaks off leave a usable set.
    seeding.commit(Cargo_lock="second")
    gate_check.dependency_seed(seeding.root, seeding.source, "shell", publish=True)
    seeding.seeder.write_text(works)
    assert not restored("broken-publication")
    gate_check.dependency_seed(seeding.root, seeding.source, "shell", publish=True)
    assert restored("published-again")


def test_seed_key_is_the_shell_and_cargo_configuration(seeding, tmp_path, monkeypatch):
    nix = tmp_path / "bin" / "nix"
    nix.parent.mkdir()
    nix.write_text(
        '#!/bin/sh\ntest "$1" = eval || exit 32\n'
        'test -n "$TEST_SHELL" || exit 1\nprintf %s "$TEST_SHELL"\n'
    )
    nix.chmod(0o700)
    monkeypatch.setenv("PATH", f"{nix.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TEST_SHELL", "/nix/store/aaa-nix-shell.drv")
    key = gate_check.shell_key(seeding.root)
    # A checked-in script, the lock and a new selector change nothing.
    seeding.commit(nix__checks__a_py="a test script", Cargo_lock="second")
    monkeypatch.setenv("AGENTCTL_GATE_SEEDER", "/another/selector")
    assert key and gate_check.shell_key(seeding.root) == key
    monkeypatch.setenv("TEST_SHELL", "/nix/store/bbb-nix-shell.drv")
    assert gate_check.shell_key(seeding.root) != key
    monkeypatch.setenv("TEST_SHELL", "/nix/store/aaa-nix-shell.drv")
    own = tmp_path / "home/.cargo/config.toml"
    own.parent.mkdir(parents=True)
    own.write_text("[build]\n")
    assert gate_check.shell_key(seeding.root) != key
    own.unlink()
    seeding.commit(**{"_cargo__config_toml": "[build]\n"})
    assert gate_check.shell_key(seeding.root) != key
    monkeypatch.setenv("TEST_SHELL", "")
    assert gate_check.shell_key(seeding.root) is None


def test_a_checkout_changed_during_the_check_is_refused(
    config, proposal, tmp_path, monkeypatch, capfd
):
    """The check passes, but what it checked is no longer the commit."""
    project, expected = gate.identity(config, proposal.project, proposal.commit)
    fake_shell(tmp_path, monkeypatch, "echo edited > marker\n")
    monkeypatch.setenv("AGENTCTL_SCRATCH", str(tmp_path))
    monkeypatch.setenv("AGENTCTL_JOB_ID", "fixture")
    with pytest.raises(ValueError, match="contains changes"):
        gate_check.check(
            project.root,
            proposal.commit,
            expected["tree"],
            expected["lock_sha256"],
            "",
            tmp_path / "reports",
        )
    assert capfd.readouterr().out == ""


def test_a_result_for_another_base_is_refused(config, proposal, monkeypatch):
    def git(*args):
        return subprocess.check_output(
            ["git", "-C", proposal.project, "-c", "user.name=T",
             "-c", "user.email=t@example.org", *args], text=True,
        ).strip()  # fmt: skip

    checked = []

    def run(config, project, expected, directory):
        checked.append(expected["base"])
        return dict(expected, task_id=1, job_id="fixture", outcome="success")

    monkeypatch.setattr(gate, "run", run)
    first = git("rev-parse", "HEAD")
    second = git("commit-tree", "HEAD^{tree}", "-p", first, "-m", "master moved")
    proposal.commit = git(
        "commit-tree", "HEAD^{tree}", "-p", second, "-m", "rebased proposal"
    )
    proposal.base = first
    assert gate.check(config, proposal)["verified"]
    receipts = config.state_dir / "gates" / "sinex" / proposal.commit
    old = (receipts / f"receipt-v4-{first}.json").read_text()
    # The signed result of the old base, under the name of the new one.
    proposal.base = second
    (receipts / f"receipt-v4-{second}.json").write_text(old)
    with pytest.raises(gate.job_queries.JobError, match="failed verification"):
        gate.check(config, proposal)
    # Without it, the new base is checked for itself.
    (receipts / f"receipt-v4-{second}.json").unlink()
    assert gate.check(config, proposal)["base"] == second
    assert checked == [first, second]
