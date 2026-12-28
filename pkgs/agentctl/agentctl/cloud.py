"""Hand a hosted task to the signed-in CLI and keep a receipt of it.

The provider owns the remote session and its lifetime. This owns one submission:
`cloud_receipts` stores what was asked for and seen, `cloud_client` runs the
native client. A submission whose fate is unknown is reported, never repeated.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from sinnix_lib.lock import LockBusy

from . import agents, cloud_client, cloud_receipts, gitcmd
from .agents import AgentError
from .exits import EXIT_OK, EXIT_REFUSED, EXIT_SUBSTRATE
from .operator_view import DETAIL, table

DEFAULT_ROWS = 20
# The baseline is evidence beside the submission, so a slow remote only costs this.
BASE_TIMEOUT_SECONDS = 30
OBSERVE_SECONDS = 40
FULL_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def register(verbs, output_arguments):
    root = verbs.add_parser(
        "cloud", help="submit hosted tasks and follow their receipts"
    )
    commands = root.add_subparsers(dest="provider", required=True)
    output_arguments(
        commands.add_parser("status", help="check the installed CLIs and logins")
    )
    check = commands.add_parser("result", help="read one exact branch from GitHub")
    check.add_argument("project")
    check.add_argument("branch")
    output_arguments(check)
    listing = commands.add_parser("list", help="recorded submissions, newest first")
    listing.add_argument("--provider", dest="client", choices=("codex", "claude"))
    listing.add_argument("--repository", metavar="OWNER/NAME")
    listing.add_argument("--job", metavar="JOB_ID", help="submissions of one job")
    listing.add_argument("--limit", type=int, default=DEFAULT_ROWS)
    output_arguments(listing)
    for name, summary in (
        ("show", "one recorded submission; contacts nothing"),
        ("check", "look at a submission's result branch now and record what is there"),
    ):
        one = commands.add_parser(name, help=summary)
        one.add_argument(
            "receipt", help="receipt ID, session ID, session URL or AgentCTL job ID"
        )
        output_arguments(one)
    bind = commands.add_parser(
        "track", help="name the result branch of a receipt that has none, once"
    )
    bind.add_argument(
        "receipt", help="receipt ID, session ID, session URL or AgentCTL job ID"
    )
    bind.add_argument("branch", help="existing branch in the receipt's repository")
    bind.add_argument(
        "--head",
        metavar="FULL_OID",
        help="the branch's full commit ID on GitHub now; required to attach it",
    )
    output_arguments(bind)
    for name, summary in (
        ("observe", "ask the provider's client for a session's state; keeps nothing"),
        ("adopt", "keep a receipt for a session that was started elsewhere"),
    ):
        one = commands.add_parser(name, help=summary)
        one.add_argument("client", choices=("codex", "claude"))
        one.add_argument("session", help="provider session ID, or Claude session URL")
        if name == "adopt":
            one.add_argument("project", help="project ID or Git checkout path")
            one.add_argument(
                "--result-branch",
                metavar="BRANCH",
                help="watch this branch for changes from its tip now",
            )
        output_arguments(one)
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
            "--key",
            help="submit this task at most once: a repeat returns its receipt "
            "(a job's own retries have a key already)",
        )
        if provider == "claude":
            run.add_argument(
                "--send-settings",
                action="store_true",
                help="let Claude send your CLAUDE.md, rules, output styles, "
                "preferences and permission rules into the session",
            )
            run.add_argument(
                "--send-repository",
                action="store_true",
                help="let Claude upload local Git data if GitHub cannot serve it",
            )
        run.add_argument(
            "--dry-run",
            action="store_true",
            help="show routing without contacting the provider",
        )
        output_arguments(run)


def probe(*cmd):
    """The exit status and output, or None when the command cannot say."""
    try:
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.returncode, (p.stdout + p.stderr).strip()


def status(provider):
    """What the installed CLI says of itself. None means that it did not say."""
    codex = provider == "codex"
    answer = probe(provider, *(["exec"] if codex else []), "--help")
    flag = None if answer is None or answer[0] else "--cloud" in answer[1]
    if codex:
        answer = probe("codex", "login", "status")
        signed_in = None if answer is None else answer[0] == 0
    else:
        answer = probe("claude", "auth", "status")
        try:
            auth = json.loads(answer[1]) if answer else None
        except ValueError:
            auth = None
        signed_in = auth.get("loggedIn") if isinstance(auth, dict) else None
    return {
        "cloud_flag": flag,
        "signed_in": signed_in if isinstance(signed_in, bool) else None,
    }


def consent(args):
    """What of the user's own the client may send beside the task."""
    return {
        name: getattr(args, f"send_{name}", False)
        for name in ("settings", "repository")
    }


def claude_consent(allowed):
    """Flags and environment that hold Claude to this launch's choice.

    Without them a choice stored earlier on this machine decides, and it can send
    personal settings with every cloud session.
    """
    environment = {
        "CLAUDE_CODE_ASK_BEFORE_CLOUD_UPLOAD": "0" if allowed["repository"] else "1"
    }
    flag = "--forward-home-settings"
    # The option is not in --help. Alone it is a usage error that contacts
    # nothing, and the error says whether this client knows it.
    answer = probe("claude", flag, "false")
    text = answer[1] if answer else ""
    if f"unknown option '{flag}'" in text:
        if allowed["settings"]:
            raise AgentError("the installed claude has no --forward-home-settings")
        return [], environment
    if "pass --cloud" not in text:
        raise AgentError(
            "cannot tell whether the installed claude would send your settings; "
            "nothing was submitted"
        )
    return [flag, "true" if allowed["settings"] else "false"], environment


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
    return root, match[1], origin


def tip(root, branch, remote="origin", timeout=gitcmd.CALL_TIMEOUT_SECONDS):
    ref = "refs/heads/" + branch
    gitcmd.git(root, "check-ref-format", ref, error=AgentError)
    listing = gitcmd.git(
        root, "ls-remote", "--refs", remote, ref, error=AgentError, timeout=timeout
    )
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
        return ["codex", "exec", "--cloud", "--json", *flags, brief]
    return ["claude", "--cloud", brief, *flags]


def baseline(root):
    """What the checkout stood on, and whether GitHub had it, at submission."""
    branch = gitcmd.git(
        root,
        "symbolic-ref",
        "--quiet",
        "--short",
        "HEAD",
        ok_statuses=(0, 1),
        error=AgentError,
    )
    base = {
        "branch": branch or None,
        "commit": gitcmd.git(root, "rev-parse", "HEAD", error=AgentError),
        "remote_commit": None,
        "remote_observed": False,
    }
    if branch:
        try:
            base["remote_commit"] = tip(root, branch, timeout=BASE_TIMEOUT_SECONDS)
            base["remote_observed"] = True
        except AgentError:
            pass
    return base


def delivery(record):
    """The result branch on GitHub now, without the checkout it was sent from."""
    head = tip(Path("/"), record["result_branch"], record["remote"])
    return {
        "observed_at": cloud_receipts.now(),
        "head": head,
        "changed": head is not None and head != record["result_before"],
    }


def note(text):
    try:
        print(text, file=sys.stderr, flush=True)
    except OSError:
        pass


def summary(row):
    client = row["client"]
    code = f" {client['exit_code']}" if client["exit_code"] is not None else ""
    parts = [
        f"{row['id']} {row['provider']} {row['repository']}: {row['submission']}",
        f"turn {row['turn']['state']}",
    ]
    if row["kind"] == "submission":
        parts.append(f"client {client['outcome'] or 'running'}{code}")
    if row["session_id"]:
        parts.append(row["session_id"])
    if row["result_branch"]:
        parts.append(f"{row['result_branch']} {delivered(row)}")
    return " · ".join(parts)


def delivered(row):
    """The last recorded look at the result branch, in a few words."""
    if not row["result_branch"]:
        return "-"
    if not (seen := row["delivery"]):
        return "not checked"
    if seen["changed"]:
        return f"changed to {seen['head'][:12]}"
    if row["delivered"]:
        return "changed, then " + ("reset" if seen["head"] else "deleted")
    return "unchanged" if seen["head"] else "absent"


def detail(row):
    lines = [summary(row), f"recorded {row['created_at']}, job {row['job_id'] or '-'}"]
    if base := row["base"]:
        lines.append(f"base {base['branch'] or 'detached'} {base['commit']}")
    if row["native"]:
        lines.extend(
            f"{name}: {value if name == 'url' else shlex.join(value)}"
            for name, value in row["native"].items()
        )
    return "\n".join(lines)


def advice(row):
    """The next step when a submission did not end well."""
    if row["submission"] == "rejected":
        return "The client never submitted the task. It can be submitted again."
    if row["submission"] == "uncertain":
        return (
            "The provider may have started this task. Look for its session there "
            "first. AgentCTL will not submit it again under the same key or job."
        )
    if row["client"]["outcome"] in ("cancelled", "lost") or row["turn"]["state"] in (
        "disconnected",
        "unobserved",
    ):
        return "Only the local client has ended. The remote session may still run."
    return None


def report(row, out, *, reused=False):
    out.write({**row, "reused": reused}, summary(row))
    if row["launcher"] == "running":
        note("Another launcher is still following this submission.")
        return EXIT_OK
    clean = row["client"]["outcome"] == "released" or row["client"]["exit_code"] == 0
    if row["provider"] == "claude":
        done = clean and row["submission"] == "submitted"
    else:
        done = clean and row["turn"]["state"] == "completed"
    if done:
        return EXIT_OK
    if text := advice(row):
        note(text)
    return EXIT_SUBSTRATE


def launch(args, config, out, root, repo, remote):
    request = cloud_receipts.digest(
        args.provider,
        repo,
        args.env,
        args.model,
        args.effort,
        args.result_branch,
        args.brief,
        consent(args),
    )
    job = os.environ.get("AGENTCTL_JOB_ID") or None
    # A retried job runs the same command again. Its job ID stays the same, so
    # the retry finds the receipt of the first attempt instead of submitting.
    key = f"key:{args.key}" if args.key else f"job:{job}:{request}" if job else None
    receipt = cloud_receipts.new_id(key)

    def same(row):
        if row["request"] != request:
            raise AgentError(f"--key was already used for another task: {receipt}")
        return row

    try:
        with cloud_receipts.exclusive(config, receipt):
            record = cloud_receipts.load(config, receipt)
            # Only a client that provably submitted nothing leaves room to retry.
            reused = record is not None and same(record)["submission"] != "rejected"
            if not reused:
                record = submit(args, config, root, repo, remote, receipt, request, job)
            row = cloud_receipts.view(record, live=False)
    except LockBusy:
        row = cloud_receipts.observe(config, receipt)
        if row is None:
            raise AgentError(
                f"another launcher is preparing {receipt}; nothing was submitted here"
            ) from None
        same(row)
        reused = True
    except OSError as exc:
        raise AgentError(f"cannot keep the cloud receipt {receipt}: {exc}") from exc
    return report(row, out, reused=reused)


def submit(args, config, root, repo, remote, receipt, request, job):
    """One submission under the receipt's lock; returns its final record."""
    command = invocation(args, repo)
    branch = args.result_branch
    installed = status(args.provider)
    if installed["cloud_flag"] is False:
        raise AgentError(
            f"the installed {args.provider} has no --cloud. Update it, then check "
            "with agentctl cloud status"
        )
    if installed["signed_in"] is False:
        raise AgentError(f"{args.provider} is not signed in")
    allowed = consent(args)
    environment = {}
    if args.provider == "claude":
        flags, environment = claude_consent(allowed)
        command += flags
    before = tip(root, branch) if branch else None
    base = baseline(root)
    if base["remote_observed"] and base["remote_commit"] != base["commit"]:
        note(f"HEAD is not the tip of {base['branch']} on GitHub.")
    record = {
        "schema_version": cloud_receipts.SCHEMA_VERSION,
        "id": receipt,
        "kind": "submission",
        "request": request,
        "provider": args.provider,
        "repository": repo,
        "remote": remote,
        "checkout": str(root),
        "base": base,
        "environment": args.env,
        "model": args.model,
        "effort": args.effort,
        "allowed": allowed if args.provider == "claude" else None,
        "result_branch": branch,
        "result_before": before,
        "job_id": job,
        "created_at": cloud_receipts.now(),
        "submission": "submitting",
        "session_id": None,
        "submitted_at": None,
        "turn": {"state": "unobserved", "observed_at": None},
        "client": {"outcome": None, "exit_code": None, "ended_at": None},
        "delivery": None,
        "delivered": None,
    }
    # Durable before the client starts. Whatever happens next, a repeat of this
    # request finds the record.
    cloud_receipts.save(config, record)
    note(f"{receipt} · {args.provider} cloud · {repo} · {args.env or 'default'}")
    output = cloud_client.OUTPUTS[args.provider]()

    def keep():
        """A full disk must not end a running client or hide its session."""
        try:
            cloud_receipts.save(config, record)
        except OSError as exc:
            note(f"Receipt not saved: {exc}. Session: {record['session_id']}")

    def changed():
        if record["session_id"] != output.session_id:
            record["session_id"] = output.session_id
            record["submission"] = "submitted" if output.session_id else "submitting"
            record["submitted_at"] = cloud_receipts.now()
        if record["turn"]["state"] != output.turn:
            record["turn"] = {
                "state": output.turn,
                "observed_at": cloud_receipts.now(),
            }
        keep()

    refused = None
    try:
        outcome, code = cloud_client.run(command, root, output, changed, environment)
    except OSError as exc:
        # The client did not start, or its output could not be read.
        refused = exc
        outcome, code = "failed", None
    ended = cloud_receipts.now()
    record["client"] = {"outcome": outcome, "exit_code": code, "ended_at": ended}
    if record["turn"]["state"] == "running":
        record["turn"] = {"state": "disconnected", "observed_at": ended}
    if record["submission"] == "submitting":
        # Codex answers an unusable command line with status 2, before any
        # request. Every other silent failure can follow an accepted request.
        never = isinstance(refused, cloud_client.NotStarted) or (
            args.provider == "codex" and outcome == "exited" and code == 2
        )
        record["submission"] = "rejected" if never else "uncertain"
    keep()
    if refused is not None:
        note(f"{args.provider}: {refused}")
    # A Claude task has only just started. A cancelled job has no time left.
    if (
        branch
        and record["submission"] != "rejected"
        and outcome != "cancelled"
        and (args.provider == "codex" or code)
    ):
        try:
            cloud_receipts.deliver(record, delivery(record))
            keep()
        except AgentError as exc:
            note(f"Result branch not checked: {exc}")
    return record


def observe(args, out):
    """One read of the remote session through the provider's own client."""
    session = cloud_receipts.session_name(args.client, args.session)
    module = f"{__package__}.cloud_observe"
    try:
        reader = importlib.import_module(module)
    except ModuleNotFoundError as exc:
        # Only the reader itself may be missing. A broken one is an error.
        if exc.name != module:
            raise
        raise AgentError(
            "this AgentCTL has no reader for live sessions (cloud_observe); "
            "the state was not observed"
        ) from None
    try:
        seen = reader.observe(
            args.client, session, cwd=Path.cwd(), timeout=OBSERVE_SECONDS
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise AgentError(f"the state was not observed: {exc}") from exc
    text = "\n".join(f"{name}: {value}" for name, value in seen.items())
    out.read(seen, text)
    return EXIT_REFUSED if seen.get("state") == "unavailable" else EXIT_OK


def adopt(args, config, out):
    """Record a session that exists already. This contacts only GitHub."""
    session = cloud_receipts.session_name(args.client, args.session)
    root, repo, remote = checkout(config, args.project)
    branch = args.result_branch
    receipt = cloud_receipts.new_id(f"adopted:{args.client}:{session}")
    known = [
        row
        for row in cloud_receipts.scan(config)[0]
        if (row["provider"], row["session_id"]) == (args.client, session)
    ]
    reused = bool(known)
    if known:
        row = known[0]
    else:
        before = tip(root, branch) if branch else None
        record = {
            "schema_version": cloud_receipts.SCHEMA_VERSION,
            "id": receipt,
            "kind": "adopted",
            "request": None,
            "provider": args.client,
            "repository": repo,
            "remote": remote,
            "checkout": str(root),
            "base": None,
            "environment": None,
            "model": None,
            "effort": None,
            "allowed": None,
            "result_branch": branch,
            "result_before": before,
            "job_id": None,
            "created_at": cloud_receipts.now(),
            # Not ours: neither the submission nor any turn was seen from here.
            "submission": "external",
            "session_id": session,
            "submitted_at": None,
            "turn": {"state": "unobserved", "observed_at": None},
            "client": {"outcome": None, "exit_code": None, "ended_at": None},
            "delivery": None,
            "delivered": None,
        }
        try:
            with cloud_receipts.exclusive(config, receipt):
                if existing := cloud_receipts.load(config, receipt):
                    record, reused = existing, True
                else:
                    cloud_receipts.save(config, record)
                row = cloud_receipts.view(record, live=False)
        except (LockBusy, OSError) as exc:
            raise AgentError(f"cannot keep the cloud receipt {receipt}: {exc}") from exc
    if row["repository"] != repo or branch not in (None, row["result_branch"]):
        raise AgentError(
            f"{session} already has the receipt {row['id']} for {row['repository']} "
            f"with result branch {row['result_branch'] or '-'}; it was left as it is"
        )
    out.write({**row, "reused": reused}, summary(row))
    return EXIT_OK


def track(args, config, out):
    """Attach the operator's result branch to a receipt that has none.

    A provider can name its branch after the submission. The branch is the
    operator's statement, so it takes the exact commit they looked at. Only the
    result fields change, never what the launch recorded.
    """
    row = cloud_receipts.find(config, args.receipt)
    receipt, branch, head = row["id"], args.branch, args.head

    def bound(record):
        """Whether this branch is attached already; any other one is final."""
        if record["result_branch"] is None:
            return False
        before = record["result_before"]
        if record["result_branch"] != branch or head not in (None, before):
            raise AgentError(
                f"{receipt} already tracks {record['result_branch']} from "
                f"{before or 'before it existed'}; it was left as it is"
            )
        return True

    def confirm():
        seen = tip(Path("/"), branch, row["remote"], timeout=BASE_TIMEOUT_SECONDS)
        if seen != head:
            raise AgentError(
                f"{branch} in {row['repository']} is {seen or 'absent'}, not {head}; "
                "nothing was attached"
            )

    reused = bound(row)
    if not reused:
        if not head or not FULL_OID.fullmatch(head):
            raise AgentError("attaching a branch needs --head with its full commit ID")
        if row["session_id"] is None:
            raise AgentError(f"{receipt} names no session that could own a branch")
        if row["launcher"] == "running":
            raise AgentError(f"{receipt} still has a running launcher; try again later")
        confirm()
        try:
            with cloud_receipts.exclusive(config, receipt):
                record = cloud_receipts.load(config, receipt)
                if record is None or record["session_id"] != row["session_id"]:
                    raise AgentError(f"{receipt} changed meanwhile; look at it again")
                reused = bound(record)
                if not reused:
                    confirm()  # a branch that moves has no settled starting point
                    record["result_branch"] = branch
                    record["result_before"] = head
                    record["result_tracked_at"] = cloud_receipts.now()
                    cloud_receipts.save(config, record)
                row = cloud_receipts.view(record, live=False)
        except LockBusy:
            raise AgentError(f"{receipt} is in use; try again later") from None
        except OSError as exc:
            raise AgentError(f"cannot update {receipt}: {exc}") from exc
    out.write({**row, "reused": reused}, summary(row))
    return EXIT_OK


def check(args, config, out):
    """Observe now what can be observed from here; keep it with the receipt."""
    row = cloud_receipts.find(config, args.receipt)
    live = {
        "observed_at": cloud_receipts.now(),
        "launcher": row["launcher"],
        "result_branch": None,
        # This reads Git only. A branch says nothing of a session that still runs.
        "session": "not observed",
    }
    if row["result_branch"]:
        seen = delivery(row)
        live["result_branch"] = {"name": row["result_branch"], **seen}
        # A launcher that is still running records its own look at the end.
        row = cloud_receipts.record_delivery(config, row["id"], seen) or row
    text = detail(row)
    if branch := live["result_branch"]:
        state = "changed" if branch["changed"] else "not changed"
        text += f"\nnow: {branch['name']} {branch['head'] or 'absent'} ({state})"
    text += "\nnow: the session itself was not observed (agentctl cloud observe)"
    out.read({"recorded": row, "live": live}, text)
    return EXIT_OK


def listing(args, config, out):
    rows, unreadable = cloud_receipts.scan(config)
    rows = [
        row
        for row in rows
        if args.client in (None, row["provider"])
        and args.job in (None, row["job_id"])
        and (args.repository or row["repository"]).lower() == row["repository"].lower()
    ]
    shown = rows[: max(args.limit, 0)]
    text = table(
        ("receipt", "recorded", "provider", "repository", "submission", "turn")
        + ("result", "session"),
        [
            (
                row["id"],
                out.clock(row["created_at"]),
                row["provider"],
                row["repository"],
                row["submission"],
                row["turn"]["state"],
                delivered(row),
                row["session_id"] or "-",
            )
            for row in shown
        ],
        fit={7: DETAIL},
    )
    out.read(
        {"receipts": shown, "total": len(rows), "unreadable": unreadable},
        "\n".join([text if shown else "(no cloud receipts)", *unreadable]),
    )
    return EXIT_REFUSED if unreadable else EXIT_OK


def dispatch(args, config, out):
    if args.provider == "status":
        report = {name: status(name) for name in ("codex", "claude")}
        words = {True: "yes", False: "no", None: "unknown"}
        out.read(
            report,
            "\n".join(
                f"{name}  --cloud: {words[row['cloud_flag']]}"
                f"  signed in: {words[row['signed_in']]}"
                for name, row in report.items()
            ),
        )
        return (
            EXIT_OK
            if all(all(row.values()) for row in report.values())
            else EXIT_REFUSED
        )
    if args.provider == "list":
        return listing(args, config, out)
    if args.provider == "show":
        row = cloud_receipts.find(config, args.receipt)
        out.read(row, detail(row))
        return EXIT_OK
    if args.provider == "check":
        return check(args, config, out)
    if args.provider == "track":
        return track(args, config, out)
    if args.provider == "observe":
        return observe(args, out)
    if args.provider == "adopt":
        return adopt(args, config, out)
    root, repo, remote = checkout(config, args.project)
    if args.provider == "result":
        sha = tip(root, args.branch)
        out.read(
            {"repository": repo, "branch": args.branch, "head": sha},
            f"{repo} {args.branch}  {sha or 'absent'}",
        )
        return EXIT_OK if sha else EXIT_REFUSED
    invocation(args, repo)
    if branch := args.result_branch:
        gitcmd.git(root, "check-ref-format", "refs/heads/" + branch, error=AgentError)
    if args.dry_run:
        out.read(
            {
                "provider": args.provider,
                "checkout": str(root),
                "repository": repo,
                "environment": args.env,
                "model": args.model,
                "effort": args.effort,
                "result_branch": branch,
                "allowed": consent(args) if args.provider == "claude" else None,
            }
        )
        return EXIT_OK
    if not (args.brief or "").strip():
        raise AgentError("supply --brief TEXT or use --dry-run")
    return launch(args, config, out, root, repo, remote)
