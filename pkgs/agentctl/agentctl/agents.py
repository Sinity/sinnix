"""Run independent engineering owners in interactive, reattachable terminals."""

import argparse
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from .config import resolve_project
from .operator_view import table


class AgentError(ValueError):
    pass


PATH_KINDS = ("repo", "home", "analysis", "note", "history", "instructions")


def project_path(config, project, kind):
    try:
        root = config.catalog().get(project).root
    except KeyError as err:
        raise AgentError(f"{err.args[0]}. See agentctl project list") from err
    if kind == "repo":
        return root
    if kind == "instructions":
        return root / "AGENTS.md"
    home = root.parent if root.name == "repo" else root
    return home if kind == "home" else home / kind


def project_root(config, selector):
    # A short project name always selects the registered checkout, even in
    # another worktree of that same project. Explicit paths remain available.
    if selector and selector.isidentifier():
        return project_path(config, selector, "repo")
    return resolve_project(config, selector).root


PREFIX = "sinnix-owner-"


def name(value):
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,35}", value):
        raise argparse.ArgumentTypeError("use a short lowercase name, digits, - or _")
    return value


def runtime_dir():
    if not (directory := os.environ.get("XDG_RUNTIME_DIR")):
        raise AgentError("a user session with XDG_RUNTIME_DIR is required")
    return Path(directory)


def socket(owner):
    return runtime_dir() / (PREFIX + owner) / "terminal"


def tmux(owner):
    return ["tmux", "-S", str(socket(owner))]


def metadata(owner):
    # Only this pane's live metadata. Never infer a session from a shared cwd.
    result = subprocess.run(
        [
            *tmux(owner),
            "display-message",
            "-p",
            "#{pane_pid}\t#{session_attached}\t#{@harness}\t#{@session_ref}\t#{@reported}\t#{@scope}\t#{pane_current_path}",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode or not result.stdout.strip():
        return None
    pid, attached, harness, ref, reported, scope, cwd = result.stdout.rstrip(
        "\n"
    ).split("\t", 6)
    return {
        "owner": owner,
        "harness": harness,
        "pid": int(pid),
        "attached": int(attached),
        "session": ref or None,
        "identified": reported == "yes",
        "scope": scope,
        "cwd": cwd,
    }


def inventory():
    for path in sorted(runtime_dir().glob(PREFIX + "*/terminal")):
        if path.is_socket():
            item = metadata(path.parent.name.removeprefix(PREFIX))
            if item:
                yield item


def prompt(args, owner):
    if args.interactive:
        return ""
    if args.bead:
        scope = (
            f"Own {args.bead}. Check its current scope and prerequisites with bd show. "
            f"Use bd update {args.bead} --claim before editing. Stop if another owner holds it."
        )
    elif args.label or args.parent:
        flag = "--label " + args.label if args.label else "--parent " + args.parent
        scope = (
            f"Work only in the Beads selection {flag}. For each new outcome run "
            f"bd ready {flag} --unassigned --claim --json. Inspect the returned issue. "
            "After delivery pull the next ready outcome. When none remain, check blockers "
            "and unclaimed work in scope, report what remains, then stop. Never poll for work."
        )
    else:
        scope = "Work within the brief below."
    return (
        f"You are independent engineering owner {owner}, actor owner-{owner}. "
        "Before claiming or editing, read AGENTS.md in this checkout and any applicable nested AGENTS.md. Run agentctl agent identify from your own shell and read the shared orchestrate and beads "
        "instructions. If the actor or owner differs, stop before claiming. Reconcile existing claims first. "
        f"{scope} Own integration, verification, publication and disposition of the affected beads. "
        "Use agentctl project path ID analysis for retained findings, never guess paths from an old prompt. "
        "Coordinate directly with peers and honor repository delivery rules. "
        "No supervising agent will collect your result."
        + ("\n\nOperator brief\n" + args.brief if args.brief else "")
    )


def launch(args, owner, root):
    harness, ref = args.harness or "claude", ""
    if args.resume:
        origin, _, native = args.resume.partition(":")
        harness = {"codex": "codex", "claude-code": "claude"}.get(origin)
        if not harness or str(uuid.UUID(native)) != native:
            raise ValueError("resume requires codex:UUID or claude-code:UUID")
        ref = args.resume
        argv = [harness, "--resume" if harness == "claude" else "resume", native]
    elif harness == "claude":
        native = str(uuid.uuid4())
        ref = "claude-code:" + native
        argv = ["claude", "--name", owner, "--session-id", native]
    else:
        argv = ["codex", "--cd", str(root)]
    if harness == "codex":
        # A shared app-server can run this owner's commands with the actor
        # and terminal environment of whichever owner first started it.
        argv.insert(1, "--no-daemon")
    if args.model:
        argv += ["--model", args.model]
    if harness == "claude" and (root / "AGENTS.md").is_file():
        argv += ["--append-system-prompt", (root / "AGENTS.md").read_text()]
    if args.resume:
        message = prompt(args, owner) if args.brief else ""
    else:
        message = prompt(args, owner)
    if message:
        argv += ["--", message + "\n"]
    # The user manager supplies the desktop environment. In particular, never
    # pass along a calling agent's identity, temp directory or job lifetime.
    selection = next(
        (
            f"{key}={getattr(args, key)}"
            for key in ("bead", "parent", "label")
            if getattr(args, key)
        ),
        "resume" if args.resume else "interactive" if args.interactive else "brief",
    )
    unit = PREFIX + owner
    cmd = [
        "systemd-run",
        "--user",
        "--quiet",
        "--collect",
        "--expand-environment=no",
        "--description=Engineering owner " + owner,
        "--slice=agent-cli.slice",
        "--property=OOMScoreAdjust=500",
        "--property=Type=exec",
        "--property=ExitType=cgroup",
        "--unit=" + unit,
        "--property=RuntimeDirectory=" + unit,
        "--property=RuntimeDirectoryMode=0700",
        "--working-directory=" + str(root),
        "--",
        shutil.which("tmux") or "tmux",
        "-S",
        str(socket(owner)),
        "-f",
        "/dev/null",
        "new-session",
        "-d",
        "-s",
        owner,
        "-x",
        "144",
        "-y",
        "42",
        "-c",
        str(root),
        "-e",
        "BEADS_ACTOR=owner-" + owner,
        "-e",
        "SINNIX_OWNER=" + owner,
        *argv,
        ";",
        "set-option",
        "@harness",
        harness,
        ";",
        "set-option",
        "@session_ref",
        ref,
        ";",
        "set-option",
        "@scope",
        selection,
    ]
    subprocess.run(cmd, check=True)
    for _ in range(60):
        if socket(owner).is_socket() and (row := metadata(owner)) and row["scope"]:
            return row
        time.sleep(0.05)
    raise RuntimeError(
        f"terminal unconfirmed, check systemctl --user status {unit} before retrying"
    )


def identify():
    owner = os.environ.get("SINNIX_OWNER", "")
    if not owner or os.environ.get("TMUX", "").split(",")[0] != str(socket(owner)):
        raise ValueError("run identify inside the owner's CLI shell")
    if os.environ.get("BEADS_ACTOR") != "owner-" + owner:
        raise AgentError("BEADS_ACTOR differs from the active owner")
    item = metadata(owner)
    if not item:
        raise ValueError("owner terminal is no longer running")
    kind = item["harness"]
    variable = "CODEX_THREAD_ID" if kind == "codex" else "CLAUDE_CODE_SESSION_ID"
    native = os.environ.get(variable)
    ref = item["session"]
    if native:
        selected = ("codex:" if kind == "codex" else "claude-code:") + str(
            uuid.UUID(native)
        )
        if ref and selected != ref:
            raise ValueError("the active session differs from the original owner")
        ref = selected
        subprocess.run([*tmux(owner), "set-option", "@session_ref", ref], check=True)
    subprocess.run([*tmux(owner), "set-option", "@reported", "yes"], check=True)
    return dict(
        item, session=ref, identified=True, actor=os.environ.get("BEADS_ACTOR", "unset")
    )


def start(args, root):
    if not any(
        (
            args.bead,
            args.label,
            args.parent,
            (args.brief or "").strip(),
            args.interactive,
            args.resume,
        )
    ):
        raise AgentError(
            "specify --brief, --bead, --label, --parent, --resume or --interactive"
        )
    if len(args.names) > 1 and not (args.label or args.parent):
        raise AgentError("multiple owners require a shared --label or --parent")
    if not args.names or len(set(args.names)) != len(args.names):
        raise AgentError("use distinct owner names")
    for owner in args.names:
        name(owner)
    if (args.interactive and args.brief) or (args.resume and args.harness):
        raise AgentError("--interactive takes no brief, --resume selects its harness")
    selection = next(
        (v for v in (args.label, args.bead, args.parent) if v is not None), None
    )
    if selection is not None:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:/-]*", selection):
            raise AgentError("invalid Beads selection")
        subprocess.run(["bd", "where"], cwd=root, stdout=subprocess.DEVNULL, check=True)
    for row in inventory():
        if row["owner"] in args.names or (
            args.resume and args.resume == row["session"]
        ):
            raise AgentError("already running, use agentctl attach " + row["owner"])
    rows = []
    for owner in args.names:
        try:
            rows.append(launch(args, owner, root))
        except (
            OSError,
            ValueError,
            RuntimeError,
            subprocess.CalledProcessError,
        ) as error:
            reason = (
                f"{error.cmd[0]} exited {error.returncode}"
                if isinstance(error, subprocess.CalledProcessError)
                else str(error)
            )
            raise AgentError(
                f"{owner}: {reason}. Inspect agentctl ls before retrying"
            ) from error
    return rows


def screen(owner):
    name(owner)
    if not metadata(owner):
        raise AgentError("no such terminal, see agentctl ls")
    return subprocess.run(
        [*tmux(owner), "capture-pane", "-p"], check=True, capture_output=True, text=True
    ).stdout.rstrip()


SHORTCUTS = ("start", "ls", "peek", "attach", "watch")


def register(verbs, output):
    agent = verbs.add_parser(
        "agent",
        help="start, inspect and steer independent engineering owners",
        description="Each owner has an interactive terminal. From anywhere, use agentctl start PROJECT NAME --brief 'scope', then agentctl attach NAME. Detach with Ctrl-b d.",
    )
    actions = agent.add_subparsers(dest="action", required=True)
    launch_parser = actions.add_parser(
        "start",
        help="open a scoped Claude or Codex terminal",
        epilog="Example: agentctl start polylogue archive query --label campaign --brief 'Unify read paths'. Multiple owners pull their own work from a shared label or parent.",
    )
    launch_parser.add_argument(
        "project", help="registered project ID or explicit checkout path"
    )
    launch_parser.add_argument(
        "names", type=name, nargs="+", metavar="NAME", help="distinct terminal name(s)"
    )
    launch_parser.add_argument(
        "--harness", choices=("claude", "codex"), help="default claude"
    )
    launch_parser.add_argument("--model", help="model accepted by the selected CLI")
    scope = launch_parser.add_mutually_exclusive_group()
    for key, description in (
        ("bead", "claim a single issue"),
        ("label", "pull ready issues with this label"),
        ("parent", "pull ready children of this issue"),
    ):
        scope.add_argument("--" + key, help=description)
    scope.add_argument(
        "--resume", help="reopen a native codex:UUID or claude-code:UUID"
    )
    scope.add_argument(
        "--interactive",
        action="store_true",
        help="open a blank terminal without submitting work",
    )
    launch_parser.add_argument(
        "--brief", help="outcome, boundaries and stopping condition"
    )
    output(launch_parser)
    output(actions.add_parser("identify", help="check in from this owner's shell"))
    output(
        actions.add_parser(
            "list", aliases=["ls"], help="show live terminals and native sessions"
        )
    )
    for verb, description in [
        ("peek", "print the current screen"),
        ("watch", "attach read-only"),
        ("attach", "steer directly, Ctrl-b d detaches"),
    ]:
        p = actions.add_parser(verb, help=description)
        p.add_argument("name", type=name)
        if verb == "peek":
            output(p)


def dispatch(args, config, out):
    action = args.action
    try:
        if action == "identify":
            row = identify()
            out.read(
                row, f"{row['owner']}  {row['session'] or '-'}  actor {row['actor']}"
            )
        elif action == "start":
            rows = start(args, project_root(config, args.project))
            out.read(
                rows,
                "\n".join(
                    f"{r['owner']}  {r['harness']}  {r['cwd']}  → agentctl attach {r['owner']}"
                    for r in rows
                ),
            )
        elif action in ("list", "ls"):
            rows = list(inventory())
            out.read(
                rows,
                table(
                    (
                        "owner",
                        "CLI",
                        "clients",
                        "identified",
                        "scope",
                        "session",
                        "checkout",
                    ),
                    [
                        (
                            r["owner"],
                            r["harness"],
                            str(r["attached"]),
                            "yes" if r["identified"] else "-",
                            r["scope"],
                            r["session"] or "-",
                            r["cwd"],
                        )
                        for r in rows
                    ],
                )
                if rows
                else "No live owners. Use agentctl start PROJECT NAME --brief 'scope'.",
            )
        elif action == "peek":
            content = screen(args.name)
            out.read({"owner": args.name, "screen": content}, content)
        else:
            if out.as_json:
                raise AgentError("use peek --json for a screen snapshot")
            if not metadata(args.name):
                raise AgentError("no such terminal, see agentctl ls")
            cmd = tmux(args.name) + ["attach-session", "-t", "=" + args.name]
            if action == "watch":
                cmd += ["-r"]
            os.environ.pop("TMUX", None)
            os.execvp(cmd[0], cmd)
    except subprocess.CalledProcessError as exc:
        raise AgentError(f"{exc.cmd[0]} failed ({exc.returncode})") from exc
    except (ValueError, OSError, RuntimeError) as exc:
        raise AgentError(str(exc)) from exc
    return 0
