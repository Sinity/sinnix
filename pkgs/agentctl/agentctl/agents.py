"""Run independent engineering owners in interactive, reattachable terminals."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime
from functools import cache
from pathlib import Path

from . import gitcmd, style
from .config import resolve_project
from .lines import reverse_lines
from .operator_view import DETAIL, TERMINAL, WRAP, table


class AgentError(ValueError):
    pass


class LaunchError(RuntimeError):
    """The terminal may already exist. Inspect it before retrying."""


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


def github_checkout(config, selector):
    """The checkout of this project or path, its OWNER/NAME on GitHub and its origin."""
    root = (
        project_path(config, selector, "repo")
        if selector.isidentifier()
        else Path(selector).resolve()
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


def project_guide(config, selector):
    root = project_root(config, selector)
    path = root / "AGENTS.md"
    guide = {"project": selector, "path": str(path)}
    if selector.isidentifier() and (root / ".git").exists():
        revision = gitcmd.git(
            root,
            "rev-parse",
            "--verify",
            "--quiet",
            "refs/remotes/origin/master^{commit}",
            ok_statuses=(0, 1),
            error=AgentError,
        )
        if revision:
            # Follow an in-tree AGENTS.md -> CLAUDE.md link in the same commit.
            result = subprocess.run(
                ["git", "cat-file", "--batch", "--follow-symlinks"],
                cwd=root,
                input=f"{revision}:AGENTS.md\n",
                text=True,
                capture_output=True,
                timeout=10,
            )
            header, _, body = result.stdout.partition("\n")
            if result.returncode or " blob " not in header:
                raise AgentError(f"cannot read {path} at origin/master ({revision})")
            return dict(guide, revision=revision, content=body.removesuffix("\n"))
    try:
        return dict(guide, content=path.read_text())
    except OSError as exc:
        raise AgentError(str(exc)) from exc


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
            "#{pane_pid}\t#{session_attached}\t#{@harness}\t#{@session_ref}\t#{@reported}\t#{@scope}\t#{@effort}\t#{session_created}\t#{pane_current_path}",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode or not result.stdout.strip():
        return None
    pid, attached, harness, ref, reported, scope, effort, created, cwd = (
        result.stdout.rstrip("\n").split("\t", 8)
    )
    return {
        "owner": owner,
        "harness": harness,
        "pid": int(pid),
        "attached": int(attached),
        "session": ref or None,
        "identified": reported == "yes",
        "scope": scope,
        # What the launch asked for. None leaves the harness its own default.
        "effort": effort or None,
        "created": int(created) if created.isdigit() else None,
        "cwd": cwd,
    }


def codex_transcript(ref: str | None) -> Path | None:
    """A Codex session's rollout, filed under the day it began. Its ID is a
    UUIDv7, whose leading 48 bits are that moment in milliseconds."""
    if not ref or not ref.startswith("codex:"):
        return None
    native = ref.removeprefix("codex:")
    sessions = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    try:
        began_at = int(native.replace("-", "")[:12], 16) / 1000
    except ValueError:
        return None
    days = {
        datetime.fromtimestamp(began_at + shift).strftime("%Y/%m/%d")
        for shift in (-86400, 0, 86400)
    }
    for day in sorted(days):
        if found := next(
            iter(sorted((sessions / day).glob(f"*-{native}.jsonl"))), None
        ):
            return found
    return None


def transcript(item) -> Path | None:
    ref = item.get("session")
    return codex_transcript(ref) or claude_transcript(ref)


def activity_age(item):
    try:
        path = transcript(item)
        if path is not None:
            return max(0, int(time.time() - path.stat().st_mtime))
    except OSError:
        pass
    return None


# Bound the cost of listing owners even when one turn produces a large rollout.
TAIL_BYTES = 4 << 20


def _tail_records(path: Path):
    """The transcript's last records, newest first."""
    with path.open("rb") as handle:
        for line, _ in reverse_lines(handle, tail_bytes=TAIL_BYTES):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def _user_texts(record):
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                yield part["text"]


def _claude_turn(record) -> str | None:
    """Whether a Claude Code record ends a turn ("idle"), belongs to one in
    progress ("active"), or says neither (None)."""
    kind = record.get("type")
    # Compaction (also while idle) writes a boundary and a summary as a user
    # message; neither starts or ends a turn, so the record before decides.
    if (
        record.get("isSidechain")
        or record.get("isMeta")
        or record.get("isCompactSummary")
    ):
        return None
    if kind == "system":
        # The CLI writes the turn's duration once the turn, hooks included,
        # has ended.
        return "idle" if record.get("subtype") == "turn_duration" else None
    if kind == "assistant":
        return "active"
    if kind == "user":
        # An interrupted turn ends with this message and nothing after it.
        if any(
            text.startswith("[Request interrupted by user")
            for text in _user_texts(record)
        ):
            return "idle"
        return "active"
    return None


def _codex_turn(record) -> str | None:
    if record.get("type") != "event_msg":
        return None
    payload = record.get("payload") or {}
    kind = payload.get("type")
    # Long turns can push task_started out of the tail. Codex records
    # individual model and tool items against the turn while it runs.
    if (
        kind == "item_completed"
        and payload.get("turn_id")
        and (payload.get("item") or {}).get("type")
        in ("CommandExecution", "Reasoning", "AgentMessage")
    ):
        return "active"
    if kind == "task_started":
        return "active"
    if kind in ("task_complete", "turn_aborted"):
        return "idle"
    return None


def finite_scope(scope):
    return scope == "brief" or scope.startswith(("bead=", "label=", "parent="))


def turn(item) -> str | None:
    """Observe the latest turn. Only an explicit final answer finishes a scope."""
    reader = _codex_turn if item["harness"] == "codex" else _claude_turn
    try:
        path = transcript(item)
        if path is None:
            return None
        ended = False
        marker = f"Finished {item['owner']}."
        eligible = finite_scope(item["scope"])
        item["last_event"] = None
        for record in _tail_records(path):
            found = reader(record)
            if item["last_event"] is None:
                kind = record.get("type")
                payload = record.get("payload") or {}
                if reader is _codex_turn:
                    kind = (
                        payload.get("type")
                        if kind in ("response_item", "event_msg")
                        else None
                    )
                if (reader is _codex_turn and found == "active") or kind in (
                    "assistant",
                    "function_call",
                    "function_call_output",
                    "custom_tool_call",
                    "custom_tool_call_output",
                    "agent_message",
                    "task_started",
                    "task_complete",
                    "turn_aborted",
                ):
                    item["last_event"] = record.get("timestamp")
                    item["progress_kind"] = kind
                if (
                    kind == "error"
                    and payload.get("codex_error_info") == "usage_limit_exceeded"
                ):
                    return "rate limit"
            if not found:
                continue
            answer = None
            if reader is _claude_turn:
                # Background notifications and the duration written after a
                # refusal do not mean the model resumed or finished its work.
                if (record.get("origin") or {}).get("kind") == "task-notification":
                    eligible = False
                    continue
                if record.get("subtype") == "turn_duration":
                    if ended:
                        eligible = False
                    ended = True
                    continue
                if record.get("isApiErrorMessage"):
                    if record.get("error") == "rate_limit":
                        parts = (record.get("message") or {}).get("content", [])
                        weekly = any(
                            isinstance(part, dict)
                            and "weekly limit" in part.get("text", "").lower()
                            for part in parts
                        )
                        return "weekly quota" if weekly else "rate limit"
                    return "API error"
                if ended and record["type"] == "assistant":
                    parts = (record.get("message") or {}).get("content")
                    if (
                        isinstance(parts, list)
                        and parts
                        and isinstance(parts[-1], dict)
                    ):
                        answer = parts[-1].get("text")
            elif record["payload"]["type"] == "task_complete":
                answer = record["payload"].get("last_agent_message")
            if (
                eligible
                and isinstance(answer, str)
                and answer.rstrip().splitlines()[-1:] == [marker]
            ):
                return "finished"
            return "idle" if ended else found
        if ended:
            return "idle"
    except OSError:
        pass
    return None


def _process_tree() -> dict[int, list[tuple[int, int]]]:
    """Children by parent, as (start time in clock ticks, pid)."""
    children: dict[int, list[tuple[int, int]]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        # The command name in parentheses may itself contain spaces; the
        # fields after it start at the state (field 3).
        fields = stat.rpartition(")")[2].split()
        children.setdefault(int(fields[1]), []).append(
            (int(fields[19]), int(entry.name))
        )
    return children


def _descendants(
    pid: int, children: dict[int, list[tuple[int, int]]]
) -> list[tuple[int, int]]:
    found, pending = [], list(children.get(pid, []))
    while pending:
        child = pending.pop()
        found.append(child)
        pending.extend(children.get(child[1], []))
    return found


AGENTCTL_NAMES = ("agentctl", ".agentctl-wrapped")


@cache
def _command_parser():
    from .cli import parser

    return parser()


def awaited_job(argv: list[str]) -> str | None:
    """What an agentctl command line blocks on: a job wait or a start --wait."""
    head = next(
        (i for i, word in enumerate(argv[:2]) if Path(word).name in AGENTCTL_NAMES),
        None,
    )
    if head is None or "job" not in argv[head + 1 :]:
        return None
    from .completion import scan

    _, path, names, _, options = scan(_command_parser(), argv[head + 1 :])
    if path == ["job", "wait"] and names:
        return "job " + names[0]
    if path == ["job", "start"] and options.get("wait") and names:
        return " ".join(names[:2])
    return None


def blocked_on(item, tree) -> str | None:
    """The job the owner's latest agentctl wait blocks on, from its process
    tree: the harness itself shows only a running tool."""
    try:
        processes = sorted(_descendants(item["pid"], tree()), reverse=True)
    except (KeyError, OSError, ValueError, IndexError):
        return None
    for _, pid in processes:
        if found := awaited_job(_cmdline(pid)):
            return found
    return None


def _cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [word.decode(errors="replace") for word in raw.split(b"\0") if word]


def observed(rows):
    """Read one process tree and one batch of awaited tasks per listing."""
    from . import pueue
    from .job_queries import job_view

    tree = cache(_process_tree)
    waiting = {}
    owners = list(rows)
    for item in owners:
        item["state"] = state(item, tree=tree, waiting=waiting)
    if waiting:
        try:
            tasks = pueue.tasks_by_ids(list(waiting))
        except (OSError, ValueError, pueue.PueueError):
            return owners  # still know what each process is waiting for
        for number, task in tasks.items():
            view = job_view(task)
            for item in waiting[number]:
                item["state"] += f" ({view['waiting_for'] or view['phase']})"
    return owners


def age_text(seconds):
    if seconds is None:
        return "-"
    for scale, unit in ((86400, "d"), (3600, "h"), (60, "m"), (1, "s")):
        if seconds >= scale or scale == 1:
            return f"{seconds // scale}{unit}"


def owner_environment():
    from .launch import caller_from_environment

    caller = caller_from_environment()
    env = [
        "GIT_TERMINAL_PROMPT=0",
        "GH_PROMPT_DISABLED=1",
        "SUDO_ASKPASS=/bin/false",
        "GIT_ASKPASS=/bin/false",
        "PIP_NO_INPUT=1",
        "GCM_INTERACTIVE=never",
    ]
    if caller.get("session"):
        origin = "claude-code" if caller["harness"] == "claude" else "codex"
        env.append(f"SINNIX_STARTER={origin}:{caller['session']}")
    return [arg for value in env for arg in ("-e", value)]


def claims(cwd, timeout=5, *, titles=None):
    try:
        result = subprocess.run(
            ["bd", "list", "--status", "in_progress", "--limit", "0", "--json"],
            cwd=cwd,
            text=True,
            capture_output=True,
            check=True,
            timeout=timeout,
        )
        by_actor = {}
        for task in json.loads(result.stdout):
            if titles is not None:
                titles[task["id"]] = task.get("title", "")
            by_actor.setdefault(task.get("assignee"), []).append(task["id"])
        return by_actor
    except subprocess.CalledProcessError as error:
        # A project that does not use Beads has no claims to hold.
        if "no beads database found" in f"{error.stdout}{error.stderr}".lower():
            return {}
        return None
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return None


def listing(within=None, *, rows=None, quick=False, config=None):
    """Live owners, optionally only those working inside the given checkouts."""
    roots = None if within is None else [Path(root) for root in within]
    projects = {}
    if rows is None:
        rows = inventory()
    if roots is not None:
        rows = (
            row
            for row in rows
            if any(Path(row["cwd"]).is_relative_to(root) for root in roots)
        )
    rows = observed(rows)
    tree = cache(_process_tree)
    titles = {}
    deadline = time.monotonic() + 1
    for row in rows:
        cwd = row["cwd"]
        if cwd not in projects:
            if quick:
                remaining = deadline - time.monotonic()
                titles[cwd] = {}
                projects[cwd] = (
                    claims(cwd, remaining, titles=titles[cwd])
                    if remaining > 0
                    else None
                )
            else:
                projects[cwd] = claims(cwd)
        people = projects[cwd]
        row["claims"] = (
            None if people is None else people.get("owner-" + row["owner"], [])
        )
        if row["state"] == "finished":
            try:
                reason = open_reason(row, row["claims"], tree)
                if not reason and config is not None and pending_jobs(config, row):
                    reason = "queued or running jobs"
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                reason = None
            if reason:
                row["state"] += ", not closed: " + reason
        if quick:
            row["claim_titles"] = [
                titles[cwd].get(key, "") for key in row["claims"] or []
            ]
        row["progress_age_seconds"] = progress_age(
            row.pop("last_event", None), time.time()
        )
        row["activity_age_seconds"] = activity_age(row)
        yield row


def pending_jobs(config, item) -> bool:
    from . import job_queries, pueue

    session = item["session"].partition(":")[2]
    for task in pueue.tasks().values():
        if task.terminal:
            continue
        launch = job_queries.read_launch_input(config, task)
        if launch is None:
            return True
        if (launch.get("caller") or {}).get("session") != session:
            continue
        # The running landing queue serves the whole project. Its caller is
        # provenance, not a waiter. Other service work (e.g. backups) is finite.
        if not (
            task.status == "Running"
            and task.group == launch.get("pool") == "service"
            and launch.get("kind") == "declared-operation"
            and launch.get("operation") == "land_queue"
        ):
            return True
    return False


RULE = re.compile(r"^─{20,}.*$", re.M)
BACKGROUND = re.compile(
    r"\b[1-9]\d* (?:shells?|monitors?|background (?:tasks?|terminals?)|(?:local )?agents?)\b",
    re.I,
)
SGR = re.compile(r"\x1b\[([0-9;:]*)m")


def background_work(item, text, tree) -> bool:
    """Whether the harness reports, or its process tree shows, work outliving
    the turn. Claude's tool shells can run outside its process tree, and only
    its footer is live: a completed turn's own summary stays on screen."""
    if item["harness"] == "codex":
        if re.search(r"\b[1-9]\d* background terminals? running\b", text, re.I):
            return True
    elif BACKGROUND.search(RULE.split(text)[-1]):
        return True
    for _, pid in _descendants(item["pid"], tree()):
        argv = _cmdline(pid)
        if argv and (
            Path(argv[0]).name in {"sh", "bash", "zsh", "fish", "dash"}
            or awaited_job(argv)
        ):
            return True
    return False


def _bright(line: str) -> str:
    """A styled line's text without its dim parts (suggestions, placeholders)."""
    dim, kept, position = False, [], 0
    for match in SGR.finditer(line):
        if not dim:
            kept.append(line[position : match.start()])
        position = match.end()
        codes = match[1].split(";")
        if codes[0] in ("38", "48"):
            continue  # a colour's own parameters are not attributes
        for code in codes:
            dim = code == "2" or (dim and code not in ("", "0", "22"))
    if not dim:
        kept.append(line[position:])
    return "".join(kept).replace("\xa0", " ").strip()


def unsent_input(styled: str) -> bool:
    """Whether the input box holds typed text, which Ctrl-d would not exit past."""
    for line in reversed(styled.splitlines()):
        plain = SGR.sub("", line)
        if plain.startswith(("›", "❯")):
            return bool(_bright(line).lstrip("›❯ "))
    return False


def open_reason(item, held, tree) -> str | None:
    """What in its terminal or claims keeps a signed-off owner open, if anything."""
    if item["attached"]:
        return "terminal attached"
    if held is None:
        return "claims unavailable"
    if held:
        return "open claims"
    text = screen(item["owner"])
    if kind := waiting_prompt(text):
        return f"{kind} prompt"
    if "esc to interrupt" in text.lower() or background_work(item, text, tree):
        return "background work"
    if unsent_input(screen(item["owner"], styled=True)):
        return "unsent input"
    return None


def can_retire(config, item) -> bool:
    if not item["identified"] or not finite_scope(item["scope"]):
        return False
    people = claims(item["cwd"])
    held = None if people is None else people.get("owner-" + item["owner"], [])
    if pending_jobs(config, item) or open_reason(item, held, _process_tree):
        return False
    current = metadata(item["owner"])
    if (
        not current
        or current["attached"]
        or any(current[key] != item[key] for key in ("session", "pid", "created"))
    ):
        return False
    return turn(item) == "finished"


def close_finished(config):
    """Ask signed-off owners to exit whose guard has cleared since their last
    turn. The Stop hook only sees the moment that turn ended."""
    closed = []
    for item in inventory():
        if turn(item) != "finished":
            continue
        try:
            if retire(config, item):
                closed.append(item["owner"])
        except (AgentError, OSError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"{item['owner']}: {error}", file=sys.stderr)
    return closed


def retire(config, item) -> bool:
    """Whether the owner was asked to exit."""
    # Stop hooks run before the harness writes its final turn boundary.
    # Wait only for that write, never for work or a new assignment.
    for _ in range(20):
        current = turn(item)
        if current == "finished":
            break
        if current not in (None, "active"):
            return False
        time.sleep(0.25)
    else:
        return False
    if can_retire(config, item):
        # Ask the native CLI to exit. Recheck the pane and attachments inside
        # tmux so an attach or a replacement owner cannot receive the keys.
        guard = (
            "#{&&:#{==:#{session_attached},0},#{==:#{pane_pid},"
            + str(item["pid"])
            + "}}"
        )
        subprocess.run(
            [*tmux(item["owner"]), "if-shell", "-F", guard, "send-keys C-d C-d"],
            check=True,
        )
        return True
    return False


def notify_idle(session, config=None):
    owner = os.environ.get("SINNIX_OWNER")
    if not owner or os.environ.get("BEADS_ACTOR") != "owner-" + owner:
        return
    item = metadata(name(owner))
    if not item or not item["session"] or item["session"].partition(":")[2] != session:
        return
    held = (claims(item["cwd"]) or {}).get("owner-" + owner)
    if not held:
        if config is not None and finite_scope(item["scope"]):
            retire(config, item)
        return
    message = f"{owner} finished a turn with open claims {', '.join(held)}. Inspect with agentctl peek {owner}."
    starter = os.environ.get("SINNIX_STARTER", "")
    if starter != item["session"] and re.fullmatch(
        r"(codex|claude-code):[0-9a-f-]{36}", starter
    ):
        try:
            subprocess.run(
                ["polylogue", "session:" + starter, "send", message],
                check=True,
                timeout=15,
            )
            return
        except (OSError, subprocess.SubprocessError):
            pass
    subprocess.run(
        [
            "notify-send",
            "--app-name=agent-attention",
            "Idle engineering owner",
            message,
        ],
        check=True,
        timeout=5,
    )


def inventory():
    """Live terminal metadata, without reading screens, transcripts or jobs."""
    for path in sorted(runtime_dir().glob(PREFIX + "*/terminal")):
        if path.is_socket():
            item = metadata(path.parent.name.removeprefix(PREFIX))
            if item:
                yield item


# Text a CLI shows while it waits for a person. agentctl only reports these;
# it never answers one (a trust or permission decision is the operator's).
PROMPTS = (
    ("trust", ("I trust this folder", "I trust these settings")),
    (
        "permission",
        (
            "Do you want to proceed?",
            "Do you want to make this edit",
            "Do you want to create",
            "Would you like to run the following command",
            "Allow command?",
        ),
    ),
)
# A list of choices, such as Codex's model or safety dialogs, replaces the
# input box: its key hint is the last line on screen.
CHOICE_HINT = re.compile(
    r"\s*(?:press )?enter (?:to )?(?:select|confirm|continue)\b", re.I
)
CHOICE = re.compile(r"\s*[›❯] \d+\. ")
# How long a briefed owner may take before its brief counts as not received.
BRIEF_GRACE = 120


def waiting_prompt(text: str) -> str | None:
    for kind, markers in PROMPTS:
        if any(marker in text for marker in markers):
            return kind
    lines = [line for line in text.splitlines() if line.strip()][-20:]
    if lines and CHOICE_HINT.match(lines[-1]) and any(map(CHOICE.match, lines)):
        return "choice"
    return None


def claude_transcript(ref: str | None) -> Path | None:
    if not ref or not ref.startswith("claude-code:"):
        return None
    native = ref.removeprefix("claude-code:")
    home = Path(
        os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".config" / "claude"
    )
    return next(iter(sorted((home / "projects").glob(f"*/{native}.jsonl"))), None)


def began(ref: str | None, owner: str, since: float | None) -> bool:
    """Only a dated user brief from this launch acknowledges a Claude start."""
    path = claude_transcript(ref)
    if path is None:
        return False
    marker = f"You are independent engineering owner {owner},"
    try:
        for record in _tail_records(path):
            if record.get("type") != "user" or not _claude_turn(record):
                continue
            if not next(_user_texts(record), "").startswith(marker):
                continue
            try:
                moment = datetime.fromisoformat(record["timestamp"]).timestamp()
            except (KeyError, TypeError, ValueError, OSError, OverflowError):
                continue
            return since is None or moment >= since
    except OSError:
        pass
    return False


def progress_age(stamp, now):
    try:
        return max(0, int(now - datetime.fromisoformat(stamp).timestamp()))
    except (ValueError, TypeError, OverflowError, OSError):
        return None


# Codex displays elapsed turn time, which can include productive work.
# Require a matching gap in transcript progress and the current status line.
NETWORK_WAIT = re.compile(
    r"[•◦] Reconnecting(?:\.\.\.|…) waiting for network "
    r"\((?:(\d+)h )?(?:(\d+)m )?(\d+)s • esc to interrupt\)"
)


def reconnecting(text, stamp, now):
    for line in reversed(text.splitlines()):
        if "esc to interrupt" in line:
            match = NETWORK_WAIT.fullmatch(line.strip())
            if not match:
                return False
            hours, minutes, seconds = map(int, match.groups("0"))
            return (
                hours * 3600 + minutes * 60 + seconds >= 300
                and (progress_age(stamp, now) or 0) >= 300
            )
    return False


def state(
    item, *, now: float | None = None, text: str | None = None, tree=None, waiting=None
) -> str:
    """What the owner is doing, as far as its terminal and transcript show."""
    if text is None:
        try:
            text = screen(item["owner"])
        except (AgentError, OSError, subprocess.CalledProcessError):
            text = ""
    if kind := waiting_prompt(text):
        return f"waiting at {kind} prompt"
    if item["identified"]:
        current = turn(item)
        # The turn can end while a background job or shell will resume it.
        tree = tree or cache(_process_tree)
        if current == "idle" and not background_work(item, text, tree):
            return "idle"
        if current in ("finished", "weekly quota", "rate limit", "API error"):
            return current
        if waited := blocked_on(item, tree):
            if waiting is not None and (match := re.fullmatch(r"job ([0-9]+)", waited)):
                waiting.setdefault(int(match[1]), []).append(item)
            return f"waiting for {waited}"
        if current == "idle":
            return "waiting: background work"
        if (
            current == "active"
            and item["harness"] == "codex"
            and reconnecting(text, item.get("last_event"), now or time.time())
        ):
            return "reconnecting"
        return "unknown" if current is None else "working"
    if not finite_scope(item["scope"]):
        return "interactive"
    age = (now or time.time()) - (item.get("created") or 0)
    if item["harness"] == "claude" and began(
        item["session"], item["owner"], item.get("created")
    ):
        return "started"
    if age < BRIEF_GRACE:
        return "starting"
    if item["harness"] == "claude":
        return "idle: brief not received"
    return "not identified"


def prompt(owner, selection, brief, project=None):
    kind, _, value = selection.partition("=")
    if not finite_scope(selection):
        return ""
    guide = (
        f"run agentctl project instructions {project} and use that guide over any stale checkout AGENTS.md"
        if project
        else "read AGENTS.md in this explicit checkout"
    )
    if kind == "bead":
        scope = (
            f"Own {value}. Check its current scope and prerequisites with bd show. "
            f"Use bd update {value} --claim before editing. Stop if another owner holds it."
        )
    elif kind in ("label", "parent"):
        flag = f"--{kind} {value}"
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
        f"Before claiming or editing, {guide}. Read applicable nested AGENTS.md. "
        "Run agentctl agent identify from your own shell and read the shared orchestrate and beads "
        "instructions. If the actor or owner differs, stop before claiming. Reconcile existing claims first. "
        f"{scope} Own integration, verification, publication and closure of the affected beads. "
        "Use agentctl project path ID analysis for retained findings, never guess paths from an old prompt. "
        "Check the peers shown by identify, and refresh agentctl ls before shared changes or delivery. "
        "Coordinate overlaps, shared checks and activation directly via polylogue session:ORIGIN:ID send. "
        "Verify any handoff. The launcher may be gone. Finish your helpers and jobs, clean scratch and "
        "retire your own published temporary worktrees with agentctl worktree clean. Record blockers "
        "on the owning beads and release claims you cannot advance. Report the outcome. "
        "Only when your assignment is finished and safe to exit, end your final answer with a separate "
        f"line exactly: Finished {owner}. Never use that line while waiting for follow-up or background work."
        + ("\n\nOperator brief\n" + brief if brief else "")
    )


# The levels each CLI accepts: `claude --help` and `codex debug models`. Which of
# them a model supports is the CLI's to decide.
EFFORTS = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("low", "medium", "high", "xhigh", "max", "ultra", "persistent"),
}


def launch(
    owner, root, *, selection, brief, harness, model, resume, project, effort=None
):
    ref = resume or ""
    if resume:
        native = resume.partition(":")[2]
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
    if model:
        argv += ["--model", model]
    if effort and harness == "claude":
        argv += ["--effort", effort]
    elif effort:
        # Codex has no effort flag. The value is a TOML string.
        argv += ["-c", f'model_reasoning_effort="{effort}"']
    message = prompt(owner, selection, brief, project)
    if message:
        argv += ["--", message + "\n"]
    # The user manager supplies the desktop environment. In particular, never
    # pass along a calling agent's identity, temp directory or job lifetime.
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
        *owner_environment(),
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
        "@effort",
        effort or "",
        ";",
        "set-option",
        "@scope",
        selection,
        # Private servers ignore tmux.conf. Kitty needs its own keyboard
        # protocol, not xterm modifyOtherKeys. Push/pop it on client
        # attach/detach and preserve Shift+Enter even in a legacy pane.
        ";",
        "set-option",
        "-s",
        "extended-keys",
        "on",
        ";",
        "set-option",
        "-as",
        "terminal-features",
        ",xterm-kitty:extkeys",
        ";",
        "set-option",
        "-as",
        "terminal-overrides",
        r",xterm-kitty:Eneks=\E[>1u:Dseks=\E[<u",
        ";",
        "bind-key",
        "-n",
        "S-Enter",
        "send-keys",
        "-l",
        "\x1b[13;2u",
    ]
    submitted = time.time()
    subprocess.run(cmd, check=True)
    for _ in range(60):
        if socket(owner).is_socket() and (row := metadata(owner)) and row["scope"]:
            return acknowledge(row, since=submitted) if message else row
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
            raise ValueError(
                f"this shell belongs to session {selected}, but owner {owner} runs "
                f"session {ref}; run agentctl agent identify from that session's "
                "own shell, not from a subagent or another session"
            )
        ref = selected
        subprocess.run([*tmux(owner), "set-option", "@session_ref", ref], check=True)
    subprocess.run([*tmux(owner), "set-option", "@reported", "yes"], check=True)
    return dict(
        item, session=ref, identified=True, actor=os.environ.get("BEADS_ACTOR", "unset")
    )


def _project_ids(config):
    """Resolve each checkout once per command, even if a peer has vanished."""

    @cache
    def lookup(cwd):
        try:
            return resolve_project(config, cwd).project_id
        except (OSError, ValueError):
            return None

    return lookup


def peers(config, item):
    """Use the project ID across checkouts, including concurrent launches."""
    lookup = _project_ids(config)
    project = lookup(item["cwd"])
    if project is None:
        raise AgentError("cannot identify this terminal's project")
    yield from listing(
        rows=(
            row
            for row in inventory()
            if row["owner"] != item["owner"] and lookup(row["cwd"]) == project
        )
    )


def start(
    root,
    names,
    *,
    project=None,
    brief=None,
    harness=None,
    model=None,
    effort=None,
    bead=None,
    label=None,
    parent=None,
    interactive=False,
    resume=None,
):
    """Validate one launch for the CLI and gateway before starting any owner."""
    choices = [
        (key, value)
        for key, value in (("bead", bead), ("label", label), ("parent", parent))
        if value is not None
    ]
    if len(choices) + interactive + (resume is not None) > 1:
        raise AgentError(
            "choose only one of bead, label, parent, interactive or resume"
        )
    if brief is not None and not brief.strip():
        raise AgentError("the brief cannot be blank")
    if harness not in (None, "claude", "codex"):
        raise AgentError("choose claude or codex")
    if not names or len(set(names)) != len(names):
        raise AgentError("use distinct owner names")
    for owner in names:
        name(owner)
    if len(names) > 1 and not (label or parent):
        raise AgentError("multiple owners require a shared --label or --parent")
    if choices:
        key, value = choices[0]
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:/-]*", value):
            raise AgentError("invalid Beads selection")
        selection = f"{key}={value}"
        subprocess.run(["bd", "where"], cwd=root, stdout=subprocess.DEVNULL, check=True)
    elif interactive:
        if brief:
            raise AgentError("--interactive takes no brief")
        selection = "interactive"
    elif resume is not None:
        if harness:
            raise AgentError("--resume selects its harness")
        origin, _, native = resume.partition(":")
        harness = {"codex": "codex", "claude-code": "claude"}.get(origin)
        try:
            valid = harness and str(uuid.UUID(native)) == native
        except ValueError:
            valid = False
        if not valid:
            raise AgentError("resume requires codex:UUID or claude-code:UUID")
        selection = "brief" if brief else "resume"
    elif brief:
        selection = "brief"
    else:
        raise AgentError(
            "specify --brief, --bead, --label, --parent, --resume or --interactive"
        )
    harness = harness or "claude"
    if effort is not None and effort not in EFFORTS[harness]:
        raise AgentError(
            f"{harness} takes effort {', '.join(EFFORTS[harness])}, not {effort!r}"
        )
    for row in inventory():
        if row["owner"] in names or (resume and resume == row["session"]):
            raise AgentError("already running, use agentctl attach " + row["owner"])
    rows = []
    for owner in names:
        try:
            rows.append(
                launch(
                    owner,
                    root,
                    project=project,
                    selection=selection,
                    brief=brief,
                    harness=harness,
                    model=model,
                    effort=effort,
                    resume=resume,
                )
            )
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
            raise LaunchError(
                f"{owner}: {reason}. Inspect agentctl ls before retrying"
            ) from error
    return rows


ACKNOWLEDGE_SECONDS = 90


def acknowledge(
    row, *, since=None, deadline: float = ACKNOWLEDGE_SECONDS, poll: float = 1.0
):
    """Follow this pane only. Codex publishes its native ID at identify."""
    owner = row["owner"]
    end = time.monotonic() + (
        min(deadline, 10) if row["harness"] == "codex" else deadline
    )
    while True:
        current = metadata(owner)
        if not current or any(
            current[k] != row[k] for k in ("pid", "created", "harness")
        ):
            raise RuntimeError("the terminal ended or was replaced before starting")
        text = screen(owner)
        if kind := waiting_prompt(text):
            raise RuntimeError(
                f"the session is waiting at a {kind} prompt. The operator can decide "
                f"with agentctl attach {owner}"
            )
        if current["harness"] == "codex":
            if current["identified"] and current["session"]:
                return dict(current, state="started")
            if time.monotonic() >= end:
                return dict(current, state="starting")
        elif began(
            current["session"], owner, since if since is not None else row["created"]
        ):
            return dict(current, state="started")
        elif time.monotonic() >= end:
            raise RuntimeError(
                f"the session has not started on its brief after {deadline:.0f}s; "
                f"agentctl peek {owner}"
            )
        time.sleep(poll)


def screen(owner, *, styled=False):
    name(owner)
    result = subprocess.run(
        [*tmux(owner), "capture-pane", "-ep" if styled else "-p"],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        if not metadata(owner):
            raise AgentError("no such terminal, see agentctl ls")
        result.check_returncode()
    return result.stdout.rstrip()


SHORTCUTS = ("start", "ls", "peek", "attach", "watch")


OWNER_GUIDE = """Lifecycle
  agentctl start PROJECT NAME --brief 'outcome, limits, stop condition'
  agentctl ls                 each owner: working, idle, waiting for a job, at a prompt (red)
  agentctl peek NAME          print its screen once
  agentctl watch NAME         follow it read-only
  agentctl attach NAME        type into it
  Ctrl-b then d               leave watch or attach; the owner keeps running

States
  working                     a turn is in progress
  waiting for job N, waiting: background work
                              the turn ended or blocks on work that resumes it
  waiting at ... prompt       needs you: attach and answer
  idle                        the turn ended without sign-off and nothing is running
  finished                    signed off, about to exit; "not closed" gives the obstacle

Prompts at a trust, permission or choice question are the operator's to answer.
Scoped owners exit after reporting completion with no clients, claims, finite jobs or unsent input.
For an interactive session exit the CLI from attach (/exit or Ctrl-d twice)."""


def render_listing(rows, width=TERMINAL):
    """Owners first by identity and state; session and checkout stay whole,
    beside the row when the terminal is wide enough and under it otherwise."""
    if width is TERMINAL:
        width = style.columns()
    if not rows:
        return (
            "No live owners. Start one with "
            + style.command("agentctl start PROJECT NAME --brief 'scope'")
            + " (see agentctl agent -h)."
        )
    return (
        table(
            (
                "owner",
                "CLI",
                "clients",
                "state",
                "last",
                "claims",
                "scope",
                "session",
                "checkout",
            ),
            [
                (
                    r["owner"],
                    r["harness"],
                    str(r["attached"]),
                    r["state"],
                    age_text(r["activity_age_seconds"]),
                    (", ".join(r["claims"]) or "-") if r["claims"] is not None else "?",
                    r["scope"],
                    r["session"] or "-",
                    r["cwd"],
                )
                for r in rows
            ],
            {3: style.state, 7: style.muted, 8: style.muted},
            fit={3: WRAP, 5: WRAP, 7: DETAIL, 8: DETAIL},
            width=width,
        )
        + "\n"
        + style.muted(style.flow(NEXT_STEPS, width, separator=" · ", indent=""))
    )


NEXT_STEPS = (
    "peek NAME · watch NAME (read-only) · attach NAME (steer) · detach with Ctrl-b d"
)


def _detach_hint(name, read_only):
    mode = "read-only" if read_only else "steering"
    print(
        f"{style.heading(name)} {style.muted(mode + ':')} "
        f"{style.command('Ctrl-b', sys.stderr)} then {style.command('d', sys.stderr)} detaches; "
        "the owner keeps running.",
        file=sys.stderr,
    )


def register(verbs, output):
    agent = verbs.add_parser(
        "agent",
        help="start, inspect and steer independent engineering owners",
        description="Each owner is an interactive Claude Code or Codex CLI in its own tmux terminal.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=OWNER_GUIDE,
    )
    actions = agent.add_subparsers(dest="action", required=True)
    actions.add_parser(
        "idle", help="report a stopped owner turn with open claims"
    ).add_argument("session")
    output(
        actions.add_parser(
            "close-finished",
            help="ask signed-off owners with nothing left open to exit",
        )
    )
    launch_parser = actions.add_parser(
        "start",
        help="open a scoped Claude or Codex terminal",
        description="Open an owner terminal and submit its first turn. Returns once the session has begun on the brief, or fails naming the prompt it waits at.",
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
    launch_parser.add_argument(
        "--effort",
        metavar="LEVEL",
        help="reasoning effort for this owner: "
        + "; ".join(f"{cli} {', '.join(levels)}" for cli, levels in EFFORTS.items())
        + ". Default: the CLI's own setting",
    )
    scope = launch_parser.add_mutually_exclusive_group()
    for key, description in (
        ("bead", "claim a single issue"),
        ("label", "pull ready issues with this label"),
        ("parent", "pull ready children of this issue"),
    ):
        scope.add_argument("--" + key, help=description)
    scope.add_argument(
        "--resume", help="reopen the session codex:UUID or claude-code:UUID"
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
    listing_parser = actions.add_parser(
        "list", aliases=["ls"], help="show live terminals and their sessions"
    )
    listing_parser.add_argument(
        "--quick", action="store_true", help="allow one second total for claims"
    )
    output(listing_parser)
    for verb, description in [
        ("peek", "print the current screen"),
        ("watch", "follow read-only; Ctrl-b then d detaches"),
        ("attach", "type into it; Ctrl-b then d detaches"),
    ]:
        p = actions.add_parser(verb, help=description)
        p.add_argument("name", type=name)
        if verb == "watch":
            p.add_argument("--pid", type=int, help="only watch this owner process")
        if verb == "peek":
            output(p)


def dispatch(args, config, out):
    action = args.action
    try:
        if action == "idle":
            notify_idle(args.session, config)
        elif action == "close-finished":
            closed = close_finished(config)
            out.read(closed, "\n".join("closing " + owner for owner in closed))
        elif action == "identify":
            row = identify()
            row["peers"] = list(peers(config, row))
            text = f"{row['owner']}  {row['session'] or '-'}  actor {row['actor']}"
            if row["peers"]:
                text += "\nProject peers\n" + render_listing(row["peers"])
            out.read(row, text)
        elif action == "start":
            rows = start(
                project_root(config, args.project),
                args.names,
                project=args.project if args.project.isidentifier() else None,
                brief=args.brief,
                harness=args.harness,
                model=args.model,
                effort=args.effort,
                bead=args.bead,
                label=args.label,
                parent=args.parent,
                interactive=args.interactive,
                resume=args.resume,
            )
            out.read(
                rows,
                "\n".join(
                    f"{style.heading(r['owner'])}  {r['harness']}  effort {r['effort'] or 'default'}  "
                    f"{style.state(r.get('state', '-'))}  "
                    f"{style.muted(r['cwd'])}\n"
                    + style.flow(
                        f"  → {style.command('agentctl watch ' + r['owner'])}  "
                        f"or {style.command('agentctl attach ' + r['owner'])}  (detach: Ctrl-b d)",
                        style.columns(),
                        separator="  ",
                        indent="    ",
                    )
                    for r in rows
                ),
            )
        elif action in ("list", "ls"):
            rows = list(listing(quick=args.quick, config=config))
            if out.as_json:
                lookup = _project_ids(config)
                for row in rows:
                    row["project"] = lookup(row["cwd"])
            out.read(rows, render_listing(rows))
        elif action == "peek":
            content = screen(args.name)
            out.read({"owner": args.name, "screen": content}, content)
        else:
            if out.as_json:
                raise AgentError("use peek --json for a screen snapshot")
            target = metadata(args.name)
            if not target:
                raise AgentError("no such terminal, see agentctl ls")
            if action == "watch" and args.pid is not None and args.pid != target["pid"]:
                raise AgentError("owner changed, refresh the listing")
            cmd = tmux(args.name) + ["attach-session", "-t", "=" + args.name]
            if action == "watch":
                cmd += ["-r"]
            _detach_hint(args.name, action == "watch")
            # Shown on the client's message line once attached.
            cmd += [
                ";",
                "display-message",
                "-d",
                "6000",
                f"{args.name}: {'read-only, ' if action == 'watch' else ''}Ctrl-b then d detaches; the owner keeps running",
            ]
            os.environ.pop("TMUX", None)
            os.execvp(cmd[0], cmd)
    except subprocess.CalledProcessError as exc:
        raise AgentError(f"{exc.cmd[0]} failed ({exc.returncode})") from exc
    except (ValueError, OSError, RuntimeError) as exc:
        raise AgentError(str(exc)) from exc
    return 0
