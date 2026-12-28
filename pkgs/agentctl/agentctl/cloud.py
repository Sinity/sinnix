"""Hand hosted work to the signed-in CLIs, and say what is known of it.

The provider owns the remote session and its lifetime. This owns what was sent:
a task or a later message goes out at most once, and one whose fate is unknown is
reported, never repeated. `cloud_receipts` stores what was asked for and seen,
`cloud_client` runs the native client, `cloud_refresh` looks at sessions when
somebody asks for it, `cloud_state` reads the evidence and `cloud_export` writes
it for another tool. Only `codex`, `claude` and `send` give a session anything.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from sinnix_lib.atomic import atomic_publish
from sinnix_lib.lock import LockBusy

from . import (
    agents,
    cloud_capture,
    cloud_client,
    cloud_export,
    cloud_github,
    cloud_observe,
    cloud_progress,
    cloud_receipts,
    cloud_refresh,
    cloud_state,
    cloud_submissions,
    codex_streams,
    gitcmd,
    job_queries,
)
from .agents import AgentError
from .exits import EXIT_OK, EXIT_REFUSED, EXIT_SUBSTRATE
from .github import GithubError
from .launch import caller_from_environment
from .operator_view import DETAIL, WRAP, age, table
from .projects import ProjectConfigError, load_project_adapter

DEFAULT_ROWS = 20
# The baseline is evidence beside the submission, so a slow remote only costs this.
BASE_TIMEOUT_SECONDS = 30
OBSERVE_SECONDS = 40
FULL_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
VERSION = re.compile(r"\b\d+\.\d+\.\d+\b")
# The oldest Claude Code seen to take a session ID after --cloud. What an earlier
# one does is not documented. It could start a new session with the ID as its task.
CLAUDE_SENDS = (2, 1, 355)
SELECTOR = "receipt ID, session ID, session URL or AgentCTL job ID"
EFFECTS = {
    "codex": "Starts one turn in the hosted thread and follows it. The turn uses "
    "your allowance and can change and push its branch.",
    "claude": "Queues one message in the hosted session, which wakes it if it is "
    "paused. The turn uses your allowance and can change and push its branch.",
}


def register(verbs, output_arguments):
    root = verbs.add_parser(
        "cloud", help="hosted Codex and Claude sessions: start, follow, answer"
    )
    commands = root.add_subparsers(dest="provider", required=True)

    def verb(name, summary):
        one = commands.add_parser(name, help=summary)
        output_arguments(one)
        return one

    verb("status", "what the installed CLIs can do, and whether they are signed in")
    listing = verb("list", "known sessions, those that need you first")
    listing.add_argument("--provider", dest="client", choices=("codex", "claude"))
    listing.add_argument(
        "--project", "--repository", metavar="PROJECT", help="project ID or OWNER/NAME"
    )
    listing.add_argument("--job", metavar="JOB_ID", help="what one job submitted")
    listing.add_argument("--level", choices=cloud_state.LEVELS, help="only these")
    listing.add_argument(
        "--limit", type=int, default=DEFAULT_ROWS, help="most rows; 0 for all"
    )
    listing.add_argument(
        "--brief", action="store_true", help="fewer fields in JSON, under `sessions`"
    )
    show = verb("show", "everything recorded about one session; contacts nothing")
    show.add_argument("receipt", help=SELECTOR)
    look = verb("refresh", "look at sessions now and record what is there")
    look.add_argument(
        "receipts",
        nargs="*",
        metavar="receipt",
        help=f"{SELECTOR}; without one, every session that is not settled",
    )
    send = verb("send", "queue one message in a known session, at most once")
    send.add_argument("receipt", help=SELECTOR)
    send.add_argument("--message", required=True, metavar="TEXT")
    send.add_argument(
        "--key",
        help="send the same message once more under this new name; without a "
        "key a repeat only returns the first receipt",
    )
    send.add_argument(
        "--dry-run", action="store_true", help="show the effects and send nothing"
    )
    seen = verb("ack", "mark what is known of a session as seen; stays on this machine")
    seen.add_argument("receipt", help=SELECTOR)
    seen.add_argument(
        "--mark", help="the `mark` you looked at; refused if something is new since"
    )
    find = verb("discover", "Claude sessions named by commits on a project's branches")
    find.add_argument("project", help="project ID or Git checkout path")
    adopt = verb("adopt", "keep a receipt for a session that was started elsewhere")
    observe = verb("observe", "ask Codex for a session's state; keeps nothing")
    for one in (adopt, observe):
        one.add_argument("client", choices=("codex", "claude"))
        one.add_argument("session", help="provider session ID, or Claude session URL")
    adopt.add_argument("project", help="project ID or Git checkout path")
    adopt.add_argument(
        "--result-branch",
        metavar="BRANCH",
        help="watch this branch for changes from its tip now",
    )
    check = verb("check", "look at one result branch now, through Git alone")
    check.add_argument("receipt", help=SELECTOR)
    bind = verb("track", "name the result branch of a receipt that has none, once")
    bind.add_argument("receipt", help=SELECTOR)
    bind.add_argument("branch", help="existing branch in the receipt's repository")
    bind.add_argument(
        "--head",
        metavar="FULL_OID",
        help="the branch's full commit ID on GitHub now; required to attach it",
    )
    result = verb("result", "read one exact branch from GitHub")
    result.add_argument("project")
    result.add_argument("branch")
    export = verb("export", "write what is known for another tool, as JSON lines")
    export.add_argument(
        "receipts",
        nargs="*",
        metavar="receipt",
        help=f"{SELECTOR}; without one, every session",
    )
    export.add_argument(
        "--output", metavar="FILE", help="replace this private file; default stdout"
    )
    export.add_argument(
        "--new-store",
        action="store_true",
        help="needed once after a snapshot of the file system was put back, "
        "because the receipts cannot show that",
    )
    cloud_capture.register(verb, SELECTOR)
    for provider in ("codex", "claude"):
        run = verb(provider, f"start a {provider} cloud task")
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
    answer = probe(provider, "--version")
    version = VERSION.search(answer[1]) if answer and not answer[0] else None

    def offers(*words):
        answer = probe(provider, *words, "--help")
        return None if answer is None or answer[0] else "--cloud" in answer[1]

    flag = offers(*(["exec"] if codex else []))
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
    follow_up = flag
    if flag and codex:
        follow_up = offers("exec", "resume")
    elif flag:  # the same flag starts a session, so only the version can tell
        follow_up = version and _numbers(version[0]) >= CLAUDE_SENDS
    return {
        "version": version and version[0],
        "cloud_flag": flag,
        "follow_up": follow_up,
        "signed_in": signed_in if isinstance(signed_in, bool) else None,
    }


def _numbers(version):
    return tuple(int(part) for part in version.split("."))


def ready(provider, need="cloud_flag"):
    """The installed client's own description, if it can do what is needed."""
    installed = status(provider)
    can = installed[need]
    if can is False or (can is None and need == "follow_up"):
        lacks = "has no --cloud"
        if need == "follow_up":
            lacks = "is not known to send to an existing session"
        raise AgentError(
            f"the installed {provider} {installed['version'] or ''} {lacks}. "
            "Update it, then check with agentctl cloud status"
        )
    if installed["signed_in"] is False:
        raise AgentError(f"{provider} is not signed in")
    return installed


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


def invocation(args, text):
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
    if codex:
        return ["codex", "exec", "--cloud", "--json", *flags, text]
    return ["claude", "--cloud", text, *flags]


def project_name(project, root):
    """The short name by which the operator knows this checkout, if it has one."""
    if project.isidentifier():
        return project
    try:
        return load_project_adapter(root).project_id
    except ProjectConfigError:
        return None


def launched_by(config, job):
    """The local agent session that asked for this, also through a job."""
    caller = caller_from_environment()
    if job:
        try:
            task = job_queries.read_task(config, -1, job)
            caller = (job_queries.read_launch_input(config, task) or {}).get("caller")
        except job_queries.JobError:
            pass
    if not isinstance(caller, dict) or not caller.get("session"):
        return None
    return {"harness": caller["harness"], "session_id": caller["session"]}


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


def keep_look(config, row, seen):
    """Save a look at the result branch, unless the receipt has another one now."""

    def change(record):
        if record["result_branch"] == row["result_branch"]:
            cloud_receipts.deliver(record, seen)

    return cloud_receipts.update(config, row["id"], change)


def note(text):
    try:
        print(text, file=sys.stderr, flush=True)
    except OSError:
        pass


def summary(row):
    client = row["client"]
    code = f" {client['exit_code']}" if client["exit_code"] is not None else ""
    what = "message " if row["kind"] == "follow_up" else ""
    parts = [
        f"{row['id']} {row['provider']} {row['repository']}: {what}{row['submission']}",
        f"turn {row['turn']['state']}",
    ]
    if row["kind"] != "adopted":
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


def words(name):
    return name.replace("_", " ")


def detail(row, out):
    """One session for a person: what it needs first, then the evidence."""
    row = cloud_state.present(row)
    need, facts = row["attention"], row["evidence"]
    lines = [
        f"{need['level']} · {words(need['reason'])} · as of {out.clock(need['as_of'])}",
        f"  {need['text']}",
        summary(row),
    ]
    for name, fact in facts.items():
        if fact["state"] is None:
            continue
        reason = f" ({words(fact['reason'])})" if fact.get("reason") else ""
        when = f", {out.clock(fact['as_of'])}" if fact["as_of"] else ""
        lines.append(f"{name}: {words(fact['state'])}{reason}{when}")
    if log := row.get("log"):
        lines += log_lines(log, out)
    lines.append(f"recorded {row['created_at']}, job {row['job_id'] or '-'}")
    if base := row["base"]:
        lines.append(f"base {base['branch'] or 'detached'} {base['commit']}")
    if asked := [f"{name} {row[name]}" for name in ("model", "effort") if row[name]]:
        lines.append(f"requested {', '.join(asked)}")
    if usage := row.get("usage"):
        counts = [f"{name} {count}" for name, count in usage["counters"].items()]
        extent = "first turn" if usage["scope"] == "turn" else "extent unknown"
        lines.append(f"used ({extent}): {', '.join(counts)}")
    elif gap := row.get("usage_gap"):
        lines.append(f"use unknown: {words(gap)}")
    for one in row["follow_ups"]:
        lines.append(
            f"message {one['id']} {out.clock(one['created_at'])}: "
            f"{one['submission']}, turn {one['turn']['state']}"
        )
    if native := row["native"]:
        lines.append(f"open: {cloud_state.opening(native)}")
        lines.append(f"answer: agentctl cloud send {row['session_id']} --message TEXT")
    return "\n".join(lines)


def log_lines(log, out):
    """Whether the conversation is kept here, what it lacks and the next attempt."""
    when = f", as of {out.clock(log['as_of'])}" if log["as_of"] else ""
    lines = [f"log: {log['state']}{when}. {log['text']}"]
    if log["gaps"]:
        lines.append(f"  gaps: {', '.join(map(words, log['gaps']))}")
    if log["tried_at"]:
        ended = f"failed, {words(log['trouble'])}" if log["trouble"] else "done"
        lines.append(f"  last read {out.clock(log['tried_at'])}: {ended}")
    if log["again_at"]:
        lines.append(f"  next read after {out.clock(log['again_at'])}")
    return lines


def advice(row):
    """The next step when a task or message did not end well."""
    what = "message" if row["kind"] == "follow_up" else "task"
    reason = row.get("submission_reason")  # receipts from before it have none
    why = f" Reason: {words(reason)}." if reason else ""
    if row["submission"] == "rejected":
        return f"The client never sent the {what}. It can be sent again.{why}"
    if row["submission"] == "uncertain":
        look = (
            "The message may have arrived. Look at the session first. AgentCTL will "
            "not send it again without a new --key."
            if row["kind"] == "follow_up"
            else "The provider may have started this task. Look for its session there "
            "first. AgentCTL will not submit it again under the same key or job."
        )
        return look + why
    if row["turn"]["state"] == "blocked":
        return "The session waits for a person. Open it to answer."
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


def once(config, receipt, request, hand):
    """The receipt of this request, and whether it existed before.

    ``hand`` sends under the receipt's lock and returns the final record. Only a
    client that provably sent nothing leaves room for it to run again.
    """

    def same(row):
        if row["request"] != request:
            raise AgentError(f"--key was already used for another request: {receipt}")
        return row

    try:
        with cloud_receipts.exclusive(config, receipt):
            record = cloud_receipts.load(config, receipt)
            reused = record is not None and same(record)["submission"] != "rejected"
            if not reused:
                # The second attempt goes on counting where the first one ended.
                record = hand(record.get("revision", 1) if record else 0)
            return cloud_receipts.view(record, live=False), reused
    except LockBusy:
        row = cloud_receipts.observe(config, receipt)
        if row is None:
            raise AgentError(
                f"another launcher is preparing {receipt}; nothing was sent here"
            ) from None
        return same(row), True
    except OSError as exc:
        raise AgentError(f"cannot keep the cloud receipt {receipt}: {exc}") from exc


def keep_events(config, record):
    """Where the events of this turn go, if the client prints any."""
    if record["provider"] != "codex":
        return None
    try:
        return codex_streams.Stream(codex_streams.path(config, record["id"]))
    except OSError as exc:
        note(f"The events of this turn are not kept: {exc}")
        return None


def hand_over(config, record, command, root, output, environment, text):
    """Run the client for this record and keep what it says as it says it.

    ``text`` is the message inside the command. It gets a file of its own, but
    only while the provider's confirmation of it stands.
    """
    # Durable before the client starts. Whatever happens next, a repeat of this
    # request finds the record.
    cloud_receipts.save(config, record)
    provider, opens = record["provider"], record["kind"] == "submission"

    def keep():
        """A full disk must not end a running client or hide its session."""
        try:
            cloud_receipts.save(config, record)
        except OSError as exc:
            note(f"Receipt not saved: {exc}. Session: {record['session_id']}")

    def keep_text():
        try:
            if record["submission"] == "submitted":
                cloud_submissions.keep(config, record, text)
            else:
                cloud_submissions.withdraw(config, record["id"])
        except (OSError, ValueError) as exc:
            note(f"The text of this submission is not kept: {exc}")

    def changed():
        moment = cloud_receipts.now()
        record["client"]["heard_at"] = moment
        if opens:
            record["session_id"] = output.session_id
        if decided := output.accepted != (record["submission"] == "submitted"):
            record["submission"] = "submitted" if output.accepted else "submitting"
            record["submitted_at"] = moment if output.accepted else None
        # What another session does says nothing about this message.
        if output.doubt is None and record["turn"]["state"] != output.turn:
            began = record["turn"]["started_at"]
            if output.turn == "running":
                began = began or moment
            record["turn"] = {
                "state": output.turn,
                "started_at": began,
                "observed_at": moment,
            }
        if output.doubt is None:
            record["usage"], record["usage_gap"] = cloud_client.usage(
                output.reports, record["client_version"]
            )
        keep()
        if decided:
            keep_text()

    refused, events = None, keep_events(config, record)
    try:
        outcome, code = cloud_client.run(
            command, root, output, changed, environment, events and events.write
        )
    except OSError as exc:
        # The client did not start, or its output could not be read.
        refused = exc
        outcome, code = "failed", None
    finally:
        if events:
            events.close()
    if events and events.failure:
        note(f"Not all events of this turn are kept: {events.failure}")
    ended = cloud_receipts.now()
    record["client"] |= {"outcome": outcome, "exit_code": code, "ended_at": ended}
    if record["turn"]["state"] == "running":
        record["turn"] |= {"state": "disconnected", "observed_at": ended}
    if record["submission"] == "submitting":
        # Codex answers an unusable command line with status 2, before any
        # request. Every other silent failure can follow an accepted request.
        if isinstance(refused, cloud_client.NotStarted):
            never = "client_not_started"
        elif provider == "codex" and outcome == "exited" and code == 2:
            never = "client_usage"
        else:
            never = output.refusal
        record["submission"] = "rejected" if never else "uncertain"
        record["submission_reason"] = (
            never
            or output.doubt
            or ("not_confirmed" if outcome in ("exited", "failed") else outcome)
        )
    keep()
    if record["submission"] == "rejected":  # nothing was sent, so nothing was said
        codex_streams.path(config, record["id"]).unlink(missing_ok=True)
    if refused is not None:
        note(f"{provider}: {refused}")
    return record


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

    def hand(revision):
        return submit(
            args,
            config,
            root,
            repo,
            id=receipt,
            revision=revision,
            request=request,
            job=job,
            remote=remote,
        )

    row, reused = once(config, receipt, request, hand)
    return report(row, out, reused=reused)


def submit(args, config, root, repo, *, id, revision, request, job, remote):
    """One submission under the receipt's lock; returns its final record."""
    branch = args.result_branch
    text = cloud_submissions.task(repo, args.brief, branch)
    command = invocation(args, text)
    installed = ready(args.provider)
    allowed = consent(args)
    environment = {}
    if args.provider == "claude":
        flags, environment = claude_consent(allowed)
        command += flags
    before = tip(root, branch) if branch else None
    base = baseline(root)
    if base["remote_observed"] and base["remote_commit"] != base["commit"]:
        note(f"HEAD is not the tip of {base['branch']} on GitHub.")
    record = cloud_receipts.blank(
        "submission",
        id,
        args.provider,
        revision=revision,
        request=request,
        project=project_name(args.project, root),
        repository=repo,
        remote=remote,
        checkout=str(root),
        base=base,
        environment=args.env,
        model=args.model,
        effort=args.effort,
        allowed=allowed if args.provider == "claude" else None,
        result_branch=branch,
        result_before=before,
        result_source="request" if branch else None,
        job_id=job,
        launched_by=launched_by(config, job),
        client_version=installed["version"],
    )
    note(f"{id} · {args.provider} cloud · {repo} · {args.env or 'default'}")
    codex = args.provider == "codex"
    output = cloud_client.CodexOutput() if codex else cloud_client.ClaudeOutput()
    hand_over(config, record, command, root, output, environment, text)
    # A Claude task has only just started. A cancelled job has no time left.
    if (
        branch
        and record["submission"] != "rejected"
        and record["client"]["outcome"] != "cancelled"
        and (codex or record["client"]["exit_code"])
    ):
        try:
            cloud_receipts.deliver(record, delivery(record))
            cloud_receipts.save(config, record)
        except (AgentError, OSError) as exc:
            note(f"Result branch not checked: {exc}")
    return record


def standing(row):
    """The commit a new message starts from, and whether it was looked up now."""
    known = cloud_state.evidence(row)["work"]["head"]
    if row["result_branch"] is None:
        return known, False
    try:
        head = tip(
            Path("/"), row["result_branch"], row["remote"], timeout=BASE_TIMEOUT_SECONDS
        )
    except AgentError as exc:
        note(f"Result branch not checked: {exc}")
        return known, False
    # A deleted branch still had its last commit before this message.
    return head or known, True


def send(args, config, out):
    """Queue one message in a known session, at most once."""
    row = cloud_receipts.find(config, args.receipt)
    provider, message = row["provider"], args.message
    if row["session_id"] is None:
        raise AgentError(f"{row['id']} names no session that could get a message")
    # Codex also takes a name here, and a name could be another thread.
    session = cloud_receipts.session_name(provider, row["session_id"])
    if not message.strip():
        raise AgentError("supply --message TEXT")
    need = cloud_state.attention(row)
    if args.dry_run:
        plan = {
            "provider": provider,
            "session_id": session,
            "repository": row["repository"],
            "result_branch": row["result_branch"],
            "attention": need,
            "effect": EFFECTS[provider],
        }
        out.read(plan)
        return EXIT_OK
    request = cloud_receipts.digest("message", provider, session, message)
    receipt = cloud_receipts.new_id(
        f"key:{args.key}" if args.key else f"message:{request}"
    )

    def hand(revision):
        for one in (row, *row["follow_ups"]):
            # Two clients on one thread would each hear the other's turn.
            if provider == "codex" and one["launcher"] == "running":
                raise AgentError(
                    f"{one['id']} still follows a turn of this session. Wait for it, "
                    "or cancel its job, and send the message then"
                )
        installed = ready(provider, "follow_up")
        before, looked = standing(row)
        job = os.environ.get("AGENTCTL_JOB_ID") or None
        record = cloud_receipts.blank(
            "follow_up",
            receipt,
            provider,
            revision=revision,
            request=request,
            session_id=session,
            result_before=before,
            result_seen=looked,
            job_id=job,
            launched_by=launched_by(config, job),
            client_version=installed["version"],
            **{
                name: row.get(name)
                for name in ("project", "repository", "remote", "checkout")
            },
        )
        text = cloud_submissions.message(message)
        if provider == "codex":
            output = cloud_client.CodexOutput(session)
            command = ["codex", "exec", "--json", "resume", "--cloud", session, text]
        else:
            output = cloud_client.ClaudeReply(session)
            command = ["claude", "-p", text, "--cloud", session]
            command += ["--output-format", "json"]
        root = Path(row["checkout"] or "/")
        note(f"{receipt} · {provider} cloud · message to {session}")
        if need["reason"] == "waiting_for_person":
            note("The session waits for an answer that a message may not give.")
        return hand_over(
            config,
            record,
            command,
            root if root.is_dir() else Path.home(),
            output,
            {},
            text,
        )

    sent, reused = once(config, receipt, request, hand)
    if reused and sent["launcher"] != "running":
        note(
            f"This message went out at {sent['created_at']}. Nothing was sent now. "
            "Use a new --key to send it once more."
        )
    elif (
        provider == "codex"
        and row["result_branch"]
        and sent["submission"] == "submitted"
        and sent["client"]["outcome"] == "exited"
    ):
        try:
            keep_look(config, row, delivery(row))
        except (AgentError, OSError) as exc:
            note(f"Result branch not checked: {exc}")
    return report(sent, out, reused=reused)


def observe(args, config, out):
    """One read of the remote session through the provider's own client."""
    session = cloud_receipts.session_name(args.client, args.session)
    try:
        seen = cloud_observe.observe(
            args.client, session, cwd=Path.cwd(), timeout=OBSERVE_SECONDS
        )
    except (OSError, ValueError) as exc:
        raise AgentError(f"the state was not observed: {exc}") from exc
    text = "\n".join(f"{name}: {value}" for name, value in seen.items())
    out.read(seen, text)
    return EXIT_REFUSED if seen["state"] == "unavailable" else EXIT_OK


def adopt(args, config, out):
    """Record a session that exists already. This contacts only GitHub."""
    session = cloud_receipts.session_name(args.client, args.session)
    root, repo, remote = checkout(config, args.project)
    branch = args.result_branch
    receipt = cloud_receipts.new_id(f"adopted:{args.client}:{session}")
    known = [
        row
        for row in cloud_receipts.sessions(config)[0]
        if (row["provider"], row["session_id"]) == (args.client, session)
    ]
    reused = bool(known)
    if known:
        row = known[0]
    else:
        record = cloud_receipts.blank(
            "adopted",
            receipt,
            args.client,
            project=project_name(args.project, root),
            repository=repo,
            remote=remote,
            checkout=str(root),
            result_branch=branch,
            result_before=tip(root, branch) if branch else None,
            result_source="operator" if branch else None,
            # Not ours: neither the submission nor any turn was seen from here.
            submission="external",
            session_id=session,
        )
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
    operator's statement, so it takes the exact commit they looked at. It also
    replaces a branch that only a commit's own words tied to the session. Only
    the result fields change, never what the launch recorded.
    """
    row = cloud_receipts.find(config, args.receipt)
    receipt, branch, head = row["id"], args.branch, args.head

    def bound(record):
        """Whether this branch is attached already; any other one is final."""
        if (
            record["result_branch"] is None
            or record.get("result_source") == "commit_trailer"
        ):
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
                    if record["result_branch"]:  # what was seen of the other one
                        for name in cloud_receipts.RESULT_LOOKS:
                            record[name] = None
                    record["result_branch"] = branch
                    record["result_before"] = head
                    record["result_source"] = "operator"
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
        row |= keep_look(config, row, seen) or {}
    text = detail(row, out)
    if branch := live["result_branch"]:
        state = "changed" if branch["changed"] else "not changed"
        text += f"\nnow: {branch['name']} {branch['head'] or 'absent'} ({state})"
    text += "\nnow: the session itself was not observed (agentctl cloud refresh)"
    out.read({"recorded": cloud_state.present(row), "live": live}, text)
    return EXIT_OK


def overview_text(document, out):
    rows = document["receipts"]
    if not rows:
        return "(no cloud receipts)"
    text = table(
        ("needs", "why", "seen", "provider", "repository", "branch", "session"),
        [
            (
                row["attention"]["level"],
                words(row["attention"]["reason"]),
                f"{age(row['attention']['as_of'], out.now)} ago",
                row["provider"],
                row["repository"],
                row["result_branch"] or "-",
                row["session_id"] or row["id"],
            )
            for row in rows
        ],
        fit={5: WRAP, 6: DETAIL},
    )
    counts = [f"{number} {level}" for level, number in document["counts"].items()]
    return f"{text}\n{document['total']} sessions: {', '.join(counts)}"


def listing(args, config, out):
    rows, unreadable = cloud_receipts.sessions(config)
    logs = cloud_progress.annotate(rows, cloud_progress.load(config))
    document = cloud_state.overview(
        (
            row
            for row in rows
            if args.client in (None, row["provider"])
            and (
                args.job is None
                or args.job in [one["job_id"] for one in (row, *row["follow_ups"])]
            )
            and (args.project is None or cloud_receipts.belongs(row, args.project))
            and args.level in (None, cloud_state.attention(row)["level"])
        ),
        args.limit or None,
    )
    text = overview_text(document, out)
    if logs:
        text += f"\n{cloud_progress.totals_text(logs, out.now)}"
    if args.brief:
        shown = map(cloud_state.brief, document.pop("receipts"))
        document = {"sessions": list(shown), **document}
    document |= {"logs": logs, "unreadable": unreadable}
    out.read(document, "\n".join([text, *unreadable]))
    return EXIT_REFUSED if unreadable else EXIT_OK


def refresh(args, config, out):
    """Look at sessions now and keep the evidence with their receipts."""
    if args.receipts:
        found = [cloud_receipts.find(config, one) for one in args.receipts]
        rows = list({row["id"]: row for row in found}.values())
    else:
        rows = [
            row
            for row in cloud_receipts.sessions(config)[0]
            if cloud_state.attention(row)["level"] != "settled"
        ]
    done = cloud_refresh.refresh(config, rows, every=bool(args.receipts))
    names = {row["id"] for row in rows}
    document = cloud_state.overview(
        row for row in cloud_receipts.sessions(config)[0] if row["id"] in names
    )
    lines = [overview_text(document, out)]
    for receipt, sources in done["failed"].items():
        for source, reason in sources.items():
            lines.append(f"{receipt}: {source} gave no answer ({words(reason)})")
    for receipt, reason in done["skipped"].items():
        lines.append(f"{receipt}: not looked at ({words(reason)})")
    out.read({**document, **done}, "\n".join(lines))
    return EXIT_SUBSTRATE if done["failed"] else EXIT_OK


def discover(args, config, out):
    """Claude sessions that a project's branches name; nothing is adopted."""
    _, repo, _ = checkout(config, args.project)
    try:
        found = cloud_github.authors(repo)
    except GithubError as exc:
        raise AgentError(f"GitHub was not read: {exc}") from exc
    known = {
        (row["provider"], row["session_id"]): row["id"]
        for row in cloud_receipts.sessions(config)[0]
    }
    rows = [
        {
            "provider": "claude",
            **one,
            "url": cloud_receipts.native("claude", one["session_id"])["url"],
            "receipt": known.get(("claude", one["session_id"])),
        }
        for one in found["branches"]
    ]
    text = table(
        ("session", "last commit", "branch", "receipt"),
        [
            (
                row["session_id"],
                out.clock(row["committed_at"]),
                row["branch"],
                row["receipt"] or "-",
            )
            for row in rows
        ],
        fit={2: WRAP, 3: DETAIL},
    )
    notes = [
        "A local session with Remote Control names itself in the same way.",
        f"Keep one with: agentctl cloud adopt claude SESSION {args.project}",
        "Codex offers no list of hosted threads. Adopt one by its UUID.",
    ]
    if not found["complete"]:
        notes.insert(0, "Only a part of the branches was read.")
    document = {
        "repository": repo,
        "observed_at": found["observed_at"],
        "complete": found["complete"],
        "sessions": rows,
    }
    empty = "(no claude/ branch names a session in its last commit)"
    out.read(document, "\n".join([text if rows else empty, *notes]))
    return EXIT_OK


def acknowledge(args, config, out):
    """Mark what is known of one session as seen. Contacts nobody."""
    row = cloud_receipts.find(config, args.receipt)
    mark = cloud_state.mark(row)
    if args.mark not in (None, mark):
        raise AgentError(f"something new is known about {row['id']}; look at it again")

    def seen(record):
        record["acknowledged"] = {"at": cloud_receipts.now(), "mark": mark}

    saved = cloud_receipts.update(config, row["id"], seen)
    if saved is None:
        raise AgentError(f"{row['id']} still has a running launcher")
    row = cloud_state.present({**row, **saved})
    out.write(row, f"{row['id']}: {row['attention']['text']}")
    return EXIT_OK


def export(args, config, out):
    """Write the exchange file of docs/hosted-session-exchange.md."""
    wanted = None
    if args.receipts:
        wanted = {cloud_receipts.find(config, one)["id"] for one in args.receipts}
    lines, unreadable = cloud_export.lines(config, wanted, new_store=args.new_store)
    text = "".join(line + "\n" for line in lines)
    if args.output:
        path = Path(args.output).absolute()
        try:
            atomic_publish(path, text.encode(), fsync=True)
        except (OSError, ValueError) as exc:
            raise AgentError(f"cannot write {path}: {exc}") from exc
        note(f"{len(lines)} sessions written to {path}")
    else:
        sys.stdout.write(text)
    for one in unreadable:
        note(f"Missing from the export: {one}")
    return EXIT_REFUSED if unreadable else EXIT_OK


def show(args, config, out):
    row = cloud_receipts.find(config, args.receipt)
    cloud_progress.annotate([row], cloud_progress.load(config))
    out.read(cloud_state.present(row), detail(row, out))
    return EXIT_OK


def capabilities(args, config, out):
    rows = {name: status(name) for name in ("codex", "claude")}
    said = {True: "yes", False: "no", None: "unknown"}
    out.read(
        rows,
        "\n".join(
            f"{name} {row['version'] or '(version unknown)'}"
            f"  --cloud: {said[row['cloud_flag']]}"
            f"  follow-up: {said[row['follow_up']]}"
            f"  signed in: {said[row['signed_in']]}"
            for name, row in rows.items()
        ),
    )
    needed = ("cloud_flag", "follow_up", "signed_in")
    usable = all(row[name] for row in rows.values() for name in needed)
    return EXIT_OK if usable else EXIT_REFUSED


VERBS = {
    "status": capabilities,
    "list": listing,
    "show": show,
    "refresh": refresh,
    "send": send,
    "ack": acknowledge,
    "discover": discover,
    "adopt": adopt,
    "observe": observe,
    "check": check,
    "track": track,
    "export": export,
    "capture": cloud_capture.command,
}


def dispatch(args, config, out):
    if verb := VERBS.get(args.provider):
        return verb(args, config, out)
    root, repo, remote = checkout(config, args.project)
    if args.provider == "result":
        sha = tip(root, args.branch)
        out.read(
            {"repository": repo, "branch": args.branch, "head": sha},
            f"{repo} {args.branch}  {sha or 'absent'}",
        )
        return EXIT_OK if sha else EXIT_REFUSED
    invocation(args, "")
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
