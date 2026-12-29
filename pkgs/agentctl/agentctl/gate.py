"""A successful committed-tree check is the only input to the host signer."""

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from sinnix_lib.atomic import atomic_publish

from . import gitcmd, job_queries, launch
from .config import turn_memory

NAMESPACE = "agentctl-committed-check-v2"
PROJECTS = {"polylogue", "sinex", "polylogue_sinex_common"}


def git(root, *args):
    return gitcmd.git(root, "--no-replace-objects", *args, error=job_queries.JobError)


def canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def identity(config, selector, commit, base=None):
    """The project and the fields a receipt must match. With a base the check
    is the merge check against the merge base of the commit and that base."""
    if not re.fullmatch("[a-f0-9]{40}", commit) or (
        base is not None and not re.fullmatch("[a-f0-9]{40}", base)
    ):
        raise ValueError("gate requires full lowercase commit SHAs")
    catalog = config.catalog()
    if selector in PROJECTS:
        selected = catalog.get(selector)
    else:
        repo = Path(selector).resolve(strict=True)
        common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        for project_id in sorted(PROJECTS):
            try:
                registered = catalog.get(project_id)
            except KeyError:
                continue
            if common == git(
                registered.root,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ):
                selected = replace(registered, root=repo)
                break
        else:
            raise ValueError("gate requires a registered project or linked worktree")
    repo = selected.root
    if git(repo, "cat-file", "-t", commit) != "commit":
        raise ValueError("gate requires a commit object")
    tree = git(repo, "rev-parse", commit + "^{tree}")
    if base is not None:
        if git(repo, "cat-file", "-t", base) != "commit":
            raise ValueError("gate requires a base commit object")
        base = git(repo, "merge-base", commit, base)
    lock = subprocess.check_output(
        ["git", "--no-replace-objects", "-C", repo, "show", commit + ":flake.lock"]
    )
    return selected, {
        "project": selected.project_id,
        "commit": commit,
        "tree": tree,
        "lock_sha256": hashlib.sha256(lock).hexdigest(),
        "base": base,
    }


def signing_key(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = directory / "ed25519"
    with (directory / "key.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not key.exists():
            subprocess.run(
                [
                    "ssh-keygen",
                    "-q",
                    "-t",
                    "ed25519",
                    "-N",
                    "",
                    "-C",
                    NAMESPACE,
                    "-f",
                    str(key),
                ],
                check=True,
            )
        if key.stat().st_mode & 0o077:
            raise ValueError("gate signing key is not private")
    return key


def verify(key, expected, record):
    payload = {
        k: v for k, v in record.items() if k not in ("digest", "signature", "verified")
    }
    if (
        any(payload.get(k) != value for k, value in expected.items())
        or payload.get("outcome") != "success"
        or type(payload.get("task_id")) is not int
        or not isinstance(payload.get("job_id"), str)
        or not payload["job_id"]
    ):
        return False
    data = canonical(payload)
    if record.get("digest") != "sha256:" + hashlib.sha256(data).hexdigest():
        return False
    with tempfile.TemporaryDirectory() as scratch:
        allowed = Path(scratch) / "allowed"
        signature = Path(scratch) / "signature"
        allowed.write_text("agentctl " + key.with_suffix(".pub").read_text())
        signature.write_text(record["signature"])
        return (
            subprocess.run(
                [
                    "ssh-keygen",
                    "-Y",
                    "verify",
                    "-f",
                    str(allowed),
                    "-I",
                    "agentctl",
                    "-n",
                    NAMESPACE,
                    "-s",
                    str(signature),
                ],
                input=data,
                capture_output=True,
            ).returncode
            == 0
        )


def sign(key, payload):
    data = canonical(payload)
    signature = subprocess.check_output(
        ["ssh-keygen", "-Y", "sign", "-q", "-f", str(key), "-n", NAMESPACE], input=data
    )
    return {
        **payload,
        "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
        "signature": signature.decode(),
    }


def run(config, project, expected, directory):
    # Use only the host's fixed command and environment. The checkout can be
    # dirty, and the proposal commit need not be reachable from a branch.
    env = {
        key: os.environ[key]
        for key in ("HOME", "USER", "LANG", "XDG_RUNTIME_DIR")
        if key in os.environ
    }
    env["PATH"] = "/run/current-system/sw/bin:/run/wrappers/bin"
    # Only the host selects the cache client. The proposal and the caller
    # cannot supply a compiler wrapper to the committed-tree check.
    for name in ("SCCACHE_CLIENT", "SCCACHE_DIR", "SCCACHE_SERVER_UDS"):
        if name in config.inherited_environment:
            env[name] = config.inherited_environment[name]
    host = config.inherited_environment
    if (
        expected["base"]
        and "SINNIX_GATE_SEEDER" in host
        and "SINNIX_CARGO_CACHE_ROOT" in host
    ):
        env["AGENTCTL_GATE_SEEDER"] = host["SINNIX_GATE_SEEDER"]
        env["AGENTCTL_GATE_CACHE"] = str(
            Path(host["SINNIX_CARGO_CACHE_ROOT"])
            / str(os.getuid())
            / "gates"
            / project.project_id
        )
    started = launch.enqueue(
        config,
        project=project,
        operation="gate_check",
        label=launch.label_for(project.project_id, "gate_check"),
        group="gate",
        argv=[
            sys.executable,
            "-I",
            str(Path(__file__).with_name("gate_check.py")),
            str(project.root),
            expected["commit"],
            expected["tree"],
            expected["lock_sha256"],
            expected["base"] or "",
            str(directory),
        ],
        working_directory=project.root,
        timeout_seconds=0,
        result_kind="json",
        environment=env,
        binding={"gate_commit": expected["commit"], "gate_base": expected["base"]},
        unit_properties=[f"InaccessiblePaths={config.state_dir.resolve() / 'signing'}"],
        turn_gib=turn_memory(
            config, project.project_id, "gate_check", snapshot=False, requested=False
        ),
    )
    task = started["task_id"]
    observed = job_queries.observe_wait(task, job_id=started["job_id"], config=config)
    job = observed.job
    result = job_queries.result_view(config, observed.task, job)
    value = result.get("value")
    outcome = job.get("outcome") or {}
    state = "incomplete"
    reports = None
    passed_alone, preexisting = [], []
    if isinstance(value, dict) and all(
        value.get(k) == expected[k] for k in ("commit", "tree", "lock_sha256", "base")
    ):
        passed_alone = value.get("passed_alone") or []
        preexisting = value.get("preexisting") or []
        reports = value.get("junit_path")
        if (
            job["phase"] == "succeeded"
            and outcome.get("outcome") == "success"
            and outcome.get("exit_code") == 0
            and value.get("exit_code") == 0
            and not outcome.get("cancellation")
            and not job.get("wait_timed_out")
        ):
            state = "success"
        elif outcome.get("outcome") == "failed" and value.get("exit_code", 0) > 0:
            state = "failure"
    return {
        **expected,
        "task_id": task,
        "job_id": started["job_id"],
        "attempt": job.get("attempt"),
        "junit_path": reports,
        "passed_alone": passed_alone,
        "preexisting": preexisting,
        "outcome": state,
    }


def check(config, args):
    try:
        project, expected = identity(config, args.project, args.commit, args.base)
        directory = config.state_dir / "gates" / project.project_id / args.commit
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        key = signing_key(config.state_dir / "signing")
        receipt = directory / f"receipt-v4-{expected['base'] or 'full'}.json"
        with (directory / "check.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if receipt.is_file() and not args.fresh:
                record = json.loads(receipt.read_bytes())
                if record.get("outcome") == "failure":
                    if any(record.get(k) != v for k, v in expected.items()):
                        raise ValueError("cached failure identity differs")
                    return {**record, "verified": False}
                if not verify(key, expected, record):
                    raise ValueError("gate receipt failed verification")
                return {**record, "verified": True}
            receipt.unlink(missing_ok=True)
            payload = run(config, project, expected, directory)
            if payload["outcome"] == "failure":
                atomic_publish(receipt, canonical(payload), fsync=True, mode=0o600)
            if payload["outcome"] != "success":
                return {**payload, "verified": False}
            record = sign(key, payload)
            if not verify(key, expected, record):
                raise ValueError("host signature did not verify")
            atomic_publish(receipt, canonical(record), fsync=True, mode=0o600)
            return {**record, "verified": True}
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.CalledProcessError,
    ) as error:
        raise job_queries.JobError(f"gate: {error}") from error
