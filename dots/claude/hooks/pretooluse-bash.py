#!/usr/bin/env -S python3 -I
"""PreToolUse hook for shell commands in Claude Code, Codex, pi and Antigravity.

Blocks dangerous patterns only. Build/test/resource placement is provided by
project dev environments, not by this hook.

Claude Code and Codex send the command as `tool_input.command` with the
session `cwd` and accept the same deny answer
(`hookSpecificOutput.permissionDecision`); pi's extension
(dots/pi/extensions/guard.ts) builds the same payload for its `bash` tool and
reads the same answer. Antigravity uses `toolCall.args.CommandLine` and a
top-level `decision`. The first argument selects the protocol and wording. Codex and
pi report the session directory as `cwd`, never a per-call working directory,
so the worktree rules see only the directory the session started in.

One process reads the payload once and applies every guard: this runs before
every agent Bash command, so interpreter and jq starts are the cost to avoid.
`-I` keeps a project's PYTHONPATH or sitecustomize out of the guard.
"""

import json
import os
import re
import shlex
import sys

SEPARATORS = {";", "&", "|", "&&", "||"}


def tokens_of(command):
    try:
        return list(shlex.shlex(command, posix=True, punctuation_chars=";&|"))
    except ValueError:
        return None


def any_line(pattern, text):
    """grep -E semantics: the pattern is matched against each line."""
    compiled = re.compile(pattern)
    return any(compiled.search(line) for line in text.split("\n"))


def strip_heredoc_bodies(command):
    """Drop heredoc bodies so a commit message or doc may quote a hazard.

    The opening line stays; lines up to the terminator are dropped.
    """
    opener = re.compile(r"""<<-?[ \t]*'?"?[A-Za-z_][A-Za-z0-9_]*'?"?""")
    kept, terminator = [], ""
    for line in command.split("\n"):
        if terminator:
            if line == terminator:
                terminator = ""
            continue
        match = opener.search(line)
        if match:
            terminator = re.sub(r"""^<<-?\s*|['"]""", "", match.group(0))
        kept.append(line)
    return "\n".join(kept)


def is_absolute(value):
    return value.startswith("/")


def has_absolute_option(segment, names):
    for position, option in enumerate(segment):
        if (
            option in names
            and position + 1 < len(segment)
            and is_absolute(segment[position + 1])
        ):
            return True
        if any(
            option.startswith(name + "=") and is_absolute(option.split("=", 1)[1])
            for name in names
        ):
            return True
    return False


BD_READS = {
    "show", "list", "ready", "search", "query", "count", "stats", "status",
    "where", "blocked", "graph", "dep-tree", "export", "help", "version",
    "info", "doctor", "prime", "children", "history", "diff", "context",
    "--help", "-h", "--version",
}


def actor_named(tokens, index):
    """Whether this bd invocation reads, or names the writer explicitly.

    Without --actor or BEADS_ACTOR bd falls back to the checkout's Git user, a
    fixture identity rather than the agent making the change.
    """
    start = index
    while start > 0 and tokens[start - 1] not in SEPARATORS:
        start -= 1
    if os.environ.get("BEADS_ACTOR", "").strip() or any(
        token.startswith("BEADS_ACTOR=") and token != "BEADS_ACTOR="
        for token in tokens[start:index]
    ):
        return True
    end = index + 1
    while end < len(tokens) and tokens[end] not in SEPARATORS:
        end += 1
    args = tokens[index + 1 : end]
    if any(arg == "--actor" or arg.startswith("--actor=") for arg in args):
        return True
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in {"-C", "--directory", "--db", "--database"}:
            skip = True
        elif not arg.startswith("-"):
            return arg in BD_READS
    return True


def bd_guard(command, cwd, **_):
    """bd field replace-writes, and commits or exports from a worktree."""
    tokens = tokens_of(command)
    if tokens is None:
        return None
    replace_flags = {"--notes", "--design", "--description", "-d"}
    worktree_root = os.environ.get(
        "SINNIX_WORKTREE_ROOT", "/mnt/nvme-1tb/development/worktree"
    )
    in_worktree = cwd == worktree_root or cwd.startswith(worktree_root + "/")
    command_start = True
    for index, token in enumerate(tokens):
        if token in SEPARATORS:
            command_start = True
            continue
        if command_start and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token):
            continue
        if command_start and token == "bd" and not actor_named(tokens, index):
            return "bd actor guard: name the agent's actor with --actor or BEADS_ACTOR; bd would otherwise attribute this write to the checkout's Git user."
        if (
            command_start
            and token == "bd"
            and index + 1 < len(tokens)
            and tokens[index + 1] == "update"
        ):
            end = index + 2
            while end < len(tokens) and tokens[end] not in SEPARATORS:
                end += 1
            for option in tokens[index + 2 : end]:
                if option in replace_flags or any(
                    option.startswith(flag + "=") for flag in replace_flags
                ):
                    return "bd update replace-writes blocked: use --append-notes for note history, --design-file or --body-file for file-backed updates, or read-modify-write when replacing a field is intentional."
        if in_worktree:
            end = index + 1
            while end < len(tokens) and tokens[end] not in SEPARATORS:
                end += 1
            segment = tokens[index:end]
            if (
                token == "git"
                and "commit" in segment
                and not has_absolute_option(segment, {"-C"})
            ):
                return "wrong-checkout guard: git commit from a worktree requires git -C /absolute/repository; verify the checkout before committing."
            if token == "bd" and "export" in segment:
                if not has_absolute_option(
                    segment, {"-C", "--directory"}
                ) and not has_absolute_option(segment, {"-o", "--output"}):
                    return "wrong-checkout guard: bd export from a worktree requires bd -C /absolute/repository export or -o /absolute/output."
        command_start = False
    return None


def install_guard(command, **_):
    """Imperative package installs, at command start or after a separator."""
    if any_line(
        r"(^|[;&|]\s*)(nix\s+profile\s+(install|add|remove)|cargo\s+install|pip3?\s+install|npm\s+install\s+-g)",
        command,
    ):
        return "Use declarative config instead of imperative install"
    return None


def force_push_guard(command, **_):
    """Bare force-push; --force-with-lease and --force-if-includes stay allowed."""
    # The flag must belong to the push itself: stop at a command separator.
    if any_line(r"git\s+push\b[^;&|]*\s(-f|--force)(\s|$)", command):
        return "Bare force-push blocked — use --force-with-lease or --force-if-includes"
    return None


def git_guard(stripped, **_):
    """Hook bypass and checkout-wide stashes.

    `--no-verify`, `commit -n`, and `-c core.hooksPath=...` skip the
    repository's commit and push gates; the answer to a failing hook is fixing
    what it reports. A `git stash` without a pathspec sweeps every uncommitted
    change in the checkout, including other agents' and the operator's, into
    one entry. Commit work on a branch, or stash only named paths.
    """
    tokens = tokens_of(stripped)
    if tokens is None:
        return None
    segments, current = [], []
    for token in tokens:
        if token in SEPARATORS:
            segments.append(current)
            current = []
        else:
            current.append(token)
    segments.append(current)
    valued = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
    hooked = {"commit", "push", "merge", "rebase", "am", "cherry-pick", "revert"}
    for segment in segments:
        index = 0
        while (
            index < len(segment)
            and "=" in segment[index]
            and not segment[index].startswith("-")
        ):
            index += 1
        if index >= len(segment) or os.path.basename(segment[index]) != "git":
            continue
        index += 1
        hooks_moved = False
        while index < len(segment) and segment[index].startswith("-"):
            option = segment[index]
            value = segment[index + 1] if index + 1 < len(segment) else ""
            if option == "-c" and value.lower().startswith("core.hookspath"):
                hooks_moved = True
            index += 2 if option in valued else 1
        if index >= len(segment):
            continue
        subcommand, rest = segment[index], segment[index + 1 :]
        # `commit -n` is --no-verify; in a short cluster it counts only before
        # a letter that takes a value (`-nm msg` bypasses, `-mn` is the
        # message "n"). A value-taking letter ends the cluster; a detached
        # value is skipped.
        short_n = False
        if subcommand == "commit":
            values_follow = False
            for token in rest:
                if values_follow:
                    values_follow = False
                elif token == "--":
                    break
                elif re.match(r"-[^-mFcCtSu]*n", token):
                    short_n = True
                elif re.fullmatch(r"-[a-zA-Z]*[mFcCt]", token):
                    values_follow = True
        if (subcommand in hooked and "--no-verify" in rest) or short_n or hooks_moved:
            return "git hook bypass blocked (--no-verify, commit -n, or -c core.hooksPath): it skips the repository's hooks. Fix what the hook reports and run it again."
        if subcommand == "stash":
            action = rest[0] if rest and not rest[0].startswith("-") else "push"
            if action in {"push", "save"} and "--" not in rest:
                return "git stash without paths blocked: it sweeps every uncommitted change in the checkout, including other agents' and the operator's. Commit your work on a branch, or stash only your own paths: git stash push -m <reason> -- <paths>."
    return None


POLL_ADVICE = {
    "claude-code": "Run 'agentctl job wait <task> --job-id <job_id>' (or the command you are waiting on) with run_in_background, or use Monitor, and do other work or end the turn until the notification arrives.",
    "codex": "Run the blocking command itself, such as 'agentctl job wait <task> --job-id <job_id>': it returns when the work completes, and a command that outlives the tool call stays readable through its exec session.",
    "pi": "Run the blocking command itself, such as 'agentctl job wait <task> --job-id <job_id>': it returns when the work completes.",
    "antigravity": "Use AgentCTL for long jobs and wait once with 'agentctl job wait <task> --job-id <job_id>'.",
}


def poll_guard(command, stripped, background, harness, **_):
    """Foreground polling loops.

    A loop that sleeps until a job, file or PR changes holds the agent for up
    to ten minutes, then re-issues, and every round re-reads the whole
    context: across lanes on 2026-10-24..26 that was 2,462 requests and about
    1.07 billion cached input tokens. Wait in the background instead
    (`agentctl job wait <task> --job-id <job_id>` with run_in_background, or a
    Monitor). A background loop is allowed, and so is a foreground one that
    carries `# poll-ok: <reason>` for a short, bounded poll with no completion
    event to wait on. Codex and pi have no background flag, so there the
    comment is the only exemption.
    """
    if background or any_line(r"#\s*poll-ok:\s*\S", command):
        return None
    # The sleep must sit inside the loop body: between `do` and the next `done`.
    flat = stripped.replace("\n", " ")
    if re.search(
        r"""(^|[;&|({\s'"])(until|while|for)\s.*?[;\s]do\s(?:(?!\bdone\b).)*\bsleep\s+[0-9]""",
        flat,
    ):
        return (
            "Foreground polling loop blocked: every round re-reads the whole context. "
            + POLL_ADVICE[harness]
            + " If a short, bounded foreground poll is genuinely needed, add a comment '# poll-ok: <reason>' to the command."
        )
    return None


def store_glob_guard(stripped, **_):
    """Shell glob expansion over /nix/store.

    /nix/store holds ~219k top-level entries on this host. A pattern like
    /nix/store/*/share/doc/pkg/*.html makes the shell readdir all of them and
    opendir one subpath per entry, building the match list in RAM before the
    command runs. Twice that has taken the machine down (8.3 GB RSS + 11.8 GB
    swap in a zsh stuck in D state for 22 minutes). Only an unquoted glob in
    the segment right after /nix/store/ matches, so concrete store paths and
    quoted patterns handed to a lazy tool (find -name, rg --glob) stay allowed.
    """
    if any_line(r"""(^|[^'"])/nix/store/[^\s'"]*[*?]""", stripped):
        return "Shell glob over /nix/store blocked: ~219k entries make the shell stat the whole store before your command runs (this has OOMed the host twice). Use 'find /nix/store -maxdepth 1 -name PATTERN' which streams, or resolve the one store path first (nix eval --raw, readlink, nix-locate) and search under that."
    return None


def bootloader_lock_guard(stripped, **_):
    """Bootloader re-lock on the Redmi Note 11 (spes/spesn).

    The phone runs a custom ROM on an unlocked bootloader. Relocking makes the
    bootloader demand Xiaomi-signed vbmeta/boot, so the device neither boots
    nor accepts unsigned flashes: a hard brick recoverable only through EDL
    9008 with an authorized Mi account, which this operator does not have.
    Relock is legitimate only after restoring the full stock HyperOS fastboot
    ROM and confirming it boots green; that path is deliberately not carved
    out here, and its override is running the command outside an agent
    session. 'flashing unlock' stays allowed. Anchored at a command position
    with only known wrapper prefixes, so prose mentioning it is not caught.
    """
    if any_line(
        r"(^|[;&|])\s*(sudo\s+|doas\s+|time\s+|command\s+|env\s+[^\s;&|]+\s+)*[^\s;&|]*\bfastboot\b[^;&|]*\b(flashing\s+lock(_critical)?|oem\s+lock)\b",
        stripped,
    ):
        return "Bootloader relock blocked: this device runs a custom ROM on an unlocked bootloader, so locking makes it demand Xiaomi-signed boot images it does not have -- it will neither boot nor accept flashes, which is a hard brick needing EDL 9008 + an authorized Mi account. Relock is only safe after restoring the full stock HyperOS fastboot ROM and confirming it boots green. If that is genuinely what you are doing, run the lock command outside an agent session."
    return None


def pool_control_guard(stripped, **_):
    """Shared job pools: pausing, resuming, resizing or emptying one stalls every other agent's work.

    `agentctl pools apply` only restores the declared widths, so it is allowed."""
    if "SINNIX_POOL_CONTROL=1" in stripped:
        return None
    start = r"(^|[;&|]\s*)(sudo\s+(-n\s+)?)?"
    if any_line(
        start + r"pueue\s+(pause|start|parallel|clean|reset)\b", stripped
    ) or any_line(start + r"pueue\s+kill\b[^;&|]*\s(-g|--group|-a|--all)\b", stripped):
        return (
            "Job pools are shared by every agent on this host: do not pause, resume, resize or empty one. "
            "Cancel only your own job with `agentctl job cancel`. A coordinator changing pool state on purpose "
            "prefixes the command with SINNIX_POOL_CONTROL=1 and tells the other sessions."
        )
    return None


GUARDS = (
    bd_guard,
    install_guard,
    force_push_guard,
    git_guard,
    poll_guard,
    store_glob_guard,
    bootloader_lock_guard,
    pool_control_guard,
)


def main():
    try:
        payload = json.loads(sys.stdin.read())
    except ValueError:
        return
    if not isinstance(payload, dict):
        return
    harness = (
        sys.argv[1] if sys.argv[1:2] and sys.argv[1] in POLL_ADVICE else "claude-code"
    )
    if harness == "antigravity":
        call = payload.get("toolCall")
        args = call.get("args") if isinstance(call, dict) else None
        args = args if isinstance(args, dict) else {}
        command = args.get("CommandLine") or ""
        cwd = args.get("Cwd") or payload.get("cwd") or ""
        background = args.get("IsDaemon") is True or args.get("RunPersistent") is True
    else:
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            tool_input = {}
        command = tool_input.get("command") or ""
        cwd = payload.get("cwd") or tool_input.get("cwd") or ""
        background = tool_input.get("run_in_background") in (True, "true")
    context = {
        "harness": harness,
        "command": command,
        "cwd": cwd,
        "stripped": strip_heredoc_bodies(command),
        "background": background,
    }
    for guard in GUARDS:
        reason = guard(**context)
        if reason:
            if harness == "antigravity":
                print(json.dumps({"decision": "deny", "reason": reason}))
                return
            print(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": reason,
                        }
                    }
                )
            )
            return
    if harness == "antigravity":
        print(json.dumps({"decision": "allow"}))


main()
