"""Hand a hosted task to the signed-in CLI. The provider owns its lifetime."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

from . import agents, gitcmd
from .agents import AgentError
from .exits import EXIT_OK, EXIT_REFUSED, EXIT_SUBSTRATE


def register(verbs, output_arguments):
    root = verbs.add_parser("cloud", help="run a hosted task or check its delivery")
    commands = root.add_subparsers(dest="provider", required=True)
    output_arguments(
        commands.add_parser("status", help="check the installed CLIs and logins")
    )
    check = commands.add_parser("result", help="read one exact branch from GitHub")
    check.add_argument("project")
    check.add_argument("branch")
    output_arguments(check)
    for provider in ("codex", "claude"):
        run = commands.add_parser(provider, help=f"start a {provider} cloud task")
        run.add_argument("project", help="project ID or Git checkout path")
        run.add_argument("--brief", help="task for the remote session")
        run.add_argument("--model")
        run.add_argument("--effort", choices=agents.EFFORTS[provider])
        run.add_argument(
            "--env",
            help="saved Codex environment ID"
            if provider == "codex"
            else "Claude self-hosted pool ID (ccpool_...)",
        )
        run.add_argument(
            "--result-branch",
            metavar="BRANCH",
            help="request a push here and report the observed GitHub tip",
        )
        run.add_argument(
            "--dry-run",
            action="store_true",
            help="show routing without contacting the provider",
        )
        output_arguments(run)


def probe(*cmd):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (p.stdout + p.stderr).strip() if p.returncode == 0 else None


def status(provider):
    codex = provider == "codex"
    help_text = probe(provider, *(["exec"] if codex else []), "--help") or ""
    if codex:
        signed_in = probe("codex", "login", "status") is not None
    else:
        try:
            auth = json.loads(probe("claude", "auth", "status") or "{}")
            signed_in = isinstance(auth, dict) and auth.get("loggedIn") is True
        except ValueError:
            signed_in = False
    return {"cloud_flag": "--cloud" in help_text, "signed_in": signed_in}


def checkout(config, project):
    root = (
        agents.project_path(config, project, "repo")
        if project.isidentifier()
        else Path(project).resolve()
    )
    if not (root / ".git").exists():
        raise AgentError("select the root of a Git checkout")
    origin = gitcmd.git(root, "remote", "get-url", "origin", error=AgentError)
    match = re.fullmatch(
        r"(?:(?:https://|ssh://git@)github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?/?",
        origin,
        re.ASCII | re.I,
    )
    if not match:
        raise AgentError(
            "cloud needs a GitHub origin; local-only repositories are not staged for upload"
        )
    return root, match[1]


def tip(root, branch):
    ref = "refs/heads/" + branch
    gitcmd.git(root, "check-ref-format", ref, error=AgentError)
    listing = gitcmd.git(root, "ls-remote", "--refs", "origin", ref, error=AgentError)
    return next(
        (
            sha
            for sha, name in (line.split("\t") for line in listing.splitlines())
            if name == ref
        ),
        None,
    )


def invocation(args, repo):
    codex = args.provider == "codex"
    if args.env and not codex and not args.env.startswith("ccpool_"):
        raise AgentError(
            "Claude --environment takes a self-hosted ccpool_ ID. Select a hosted profile in Claude Code on the web."
        )
    flags = []
    for option, value in (
        ("--model", args.model),
        ("--effort", args.effort),
        ("--env" if codex else "--environment", args.env),
    ):
        if value:
            flags.extend([option, value])
    brief = f"Repository {repo}. Read its project instructions.\n{args.brief or ''}"
    if args.result_branch:
        brief += f"\nPush the result to {repo} on branch {args.result_branch}."
    if codex:
        return ["codex", "exec", "--cloud", *flags, brief]
    return ["claude", "--cloud", brief, *flags]


def dispatch(args, config, out):
    if args.provider == "status":
        report = {name: status(name) for name in ("codex", "claude")}
        out.read(
            report,
            "\n".join(
                f"{name}  --cloud={row['cloud_flag']}  signed_in={row['signed_in']}"
                for name, row in report.items()
            ),
        )
        return (
            EXIT_OK
            if all(all(row.values()) for row in report.values())
            else EXIT_REFUSED
        )
    root, repo = checkout(config, args.project)
    if args.provider == "result":
        sha = tip(root, args.branch)
        out.read(
            {"repository": repo, "branch": args.branch, "head": sha},
            f"{repo} {args.branch}  {sha or 'absent'}",
        )
        return EXIT_OK if sha else EXIT_REFUSED
    command = invocation(args, repo)
    branch = args.result_branch
    if args.dry_run:
        if branch:
            gitcmd.git(
                root, "check-ref-format", "refs/heads/" + branch, error=AgentError
            )
        out.read(
            {
                "provider": args.provider,
                "checkout": str(root),
                "repository": repo,
                "environment": args.env,
                "model": args.model,
                "effort": args.effort,
                "result_branch": branch,
            }
        )
        return EXIT_OK
    if out.as_json:
        raise AgentError(
            "use --json with --dry-run, status or result; launches stream native output"
        )
    if not (args.brief or "").strip():
        raise AgentError("supply --brief TEXT or use --dry-run")
    before = tip(root, branch) if branch else None
    print(
        f"{args.provider} cloud · {repo} · {args.env or 'provider default'}",
        file=sys.stderr,
        flush=True,
    )
    if branch:
        print(f"{branch} before: {before or 'absent'}", file=sys.stderr, flush=True)
    try:
        result = subprocess.run(command, cwd=root, stdin=subprocess.DEVNULL)
    except OSError as exc:
        raise AgentError(f"cannot launch {args.provider}: {exc}") from exc
    # Claude returns on submission. Codex streams the turn, but may lose its
    # connection even after a successful push. A ref is evidence, never proof
    # that the task is done or a reason to submit a second task.
    if branch and (args.provider == "codex" or result.returncode):
        try:
            after = tip(root, branch)
            print(
                f"{branch} after: {after or 'absent'}"
                + (" (unchanged)" if before == after else " (changed)"),
                file=sys.stderr,
            )
        except AgentError as exc:
            print(f"Result unverified: {exc}", file=sys.stderr)
    if branch:
        print(
            "Check later with "
            + shlex.join(["agentctl", "cloud", "result", args.project, branch]),
            file=sys.stderr,
        )
    if result.returncode:
        print(
            "Client failed. Check the hosted session and published work before resubmitting.",
            file=sys.stderr,
        )
        return EXIT_SUBSTRATE
    return EXIT_OK
