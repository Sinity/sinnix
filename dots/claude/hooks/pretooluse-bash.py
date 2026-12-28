#!/usr/bin/env -S python3 -I
"""PreToolUse hook for shell commands in Claude Code, Codex, pi and Antigravity.

Blocks dangerous patterns only. Build/test/resource placement is provided by
project dev environments, not by this hook.

Claude Code and Codex send the command as `tool_input.command` and accept the
same deny answer (`hookSpecificOutput.permissionDecision`); pi's extension
(dots/pi/extensions/guard.ts) builds the same payload for its `bash` tool and
reads the same answer. Antigravity uses `toolCall.args.CommandLine` and a
top-level `decision`. The first argument selects the protocol and wording.

Every guard reads one parse of the command: the simple commands at command
position, after assignments and known wrappers (sudo, env, timeout, ...).
Quoted text, comments and heredoc bodies are data, so a commit message,
printf argument or document may name a hazard. The script given to
`bash -c` / `sh -c` is parsed as commands. The hook does not know the
directory a command finally runs in, so it makes no checkout decisions.

One process reads the payload once and applies every guard: this runs before
every agent Bash command, so interpreter and jq starts are the cost to avoid.
`-I` keeps a project's PYTHONPATH or sitecustomize out of the guard.
"""

import json
import os
import re
import sys

REDIRECTION = re.compile(r"<<<|<<-|<<|<>|<&|>>|>&|>\||&>>|&>|<|>")
METACHARACTERS = " \t\r\n;&|()<>"
RESERVED = {
    "!",
    "{",
    "}",
    "if",
    "then",
    "else",
    "elif",
    "fi",
    "do",
    "done",
    "while",
    "until",
    "for",
    "case",
    "esac",
    "select",
    "function",
}
SHELLS = {"sh", "bash", "dash", "zsh"}


def _closing(text, index, opening, closing):
    """Index after the bracket closing the one before ``index``, quote-aware."""
    depth = 1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char in "'\"":
            end = text.find(char, index + 1)
            if end < 0:
                raise ValueError("unterminated quote")
            index = end + 1
            continue
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    raise ValueError("unterminated expansion")


def _word(text, index):
    """One shell word starting at ``index``: (value without quotes, next index)."""
    value = []
    quoted = False
    while index < len(text) and text[index] not in METACHARACTERS:
        char = text[index]
        if char == "\\":
            if text[index + 1 : index + 2] == "\n":
                index += 2
                continue
            value.append(text[index + 1 : index + 2])
            index += 2
        elif char == "'":
            end = text.find("'", index + 1)
            if end < 0:
                raise ValueError("unterminated quote")
            value.append(text[index + 1 : end])
            quoted, index = True, end + 1
        elif char == '"':
            index += 1
            while index < len(text) and text[index] != '"':
                if text[index] == "\\" and index + 1 < len(text):
                    if text[index + 1] in '$`"\\':
                        value.append(text[index + 1])
                    elif text[index + 1] != "\n":
                        value.append(text[index : index + 2])
                    index += 2
                else:
                    value.append(text[index])
                    index += 1
            if index >= len(text):
                raise ValueError("unterminated quote")
            quoted, index = True, index + 1
        elif text.startswith("$(", index) or text.startswith("${", index):
            closing = ")" if text[index + 1] == "(" else "}"
            end = _closing(text, index + 2, text[index + 1], closing)
            value.append(text[index:end])
            index = end
        elif char == "`":
            end = text.find("`", index + 1)
            if end < 0:
                raise ValueError("unterminated command substitution")
            value.append(text[index : end + 1])
            index = end + 1
        else:
            value.append(char)
            index += 1
    return "".join(value), quoted, index


def simple_commands(text):
    """Split a script into simple commands, as lists of words.

    Separators (; & | && || newline and parentheses) end a command;
    redirections and their targets are dropped; comments and heredoc bodies
    are skipped. Raises ValueError on unbalanced quoting.
    """
    commands, current, heredocs = [], [], []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and text[index + 1 : index + 2] == "\n":
            index += 2
        elif char in " \t\r":
            index += 1
        elif char == "\n":
            index += 1
            for delimiter, tabs in heredocs:
                while index < len(text):
                    end = text.find("\n", index)
                    end = len(text) if end < 0 else end
                    line = text[index:end]
                    index = end + 1
                    if (line.lstrip("\t") if tabs else line) == delimiter:
                        break
            heredocs = []
            if current:
                commands.append(current)
                current = []
        elif char == "#":
            end = text.find("\n", index)
            index = len(text) if end < 0 else end
        elif REDIRECTION.match(text, index) and not (
            char == "&" and text[index + 1 : index + 2] != ">"
        ):
            operator = REDIRECTION.match(text, index).group(0)
            index += len(operator)
            while index < len(text) and text[index] in " \t":
                index += 1
            target, _, index = _word(text, index)
            if operator in ("<<", "<<-"):
                heredocs.append((target, operator == "<<-"))
        elif char in ";&|()":
            index += 1
            if current:
                commands.append(current)
                current = []
        else:
            word, quoted, index = _word(text, index)
            if (
                not quoted
                and word.isdecimal()
                and index < len(text)
                and text[index] in "<>"
            ):
                continue  # a file descriptor number of the next redirection
            current.append(word)
    if current:
        commands.append(current)
    return commands


ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# Wrappers that run their operand as a command, and their options that take a value.
WRAPPERS = {
    "sudo": {"-u", "-g", "-U", "-C", "-D", "-h", "-p", "-r", "-t", "-T"},
    "doas": {"-u", "-C"},
    "env": {"-u", "-C", "-S", "--unset", "--chdir"},
    "command": set(),
    "exec": {"-a"},
    "nohup": set(),
    "time": {"-f", "-o"},
    "nice": {"-n"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
}


def unwrap(words):
    """The command a wrapped invocation runs, without its assignments."""
    index = 0
    while index < len(words):
        word = words[index]
        if ASSIGNMENT.match(word):
            index += 1
            continue
        valued = WRAPPERS.get(os.path.basename(word))
        if valued is None:
            break
        name = os.path.basename(word)
        index += 1
        while index < len(words) and (
            words[index].startswith("-")
            or name == "env"
            and ASSIGNMENT.match(words[index])
        ):
            if words[index] == "--":
                index += 1
                break
            index += 2 if words[index] in valued else 1
        if name == "timeout" and index < len(words):
            index += 1  # the duration
    return words[index:]


def invocations(text):
    """Every command at command position, in order, with nested ``sh -c`` scripts.

    A reserved word is its own one-word entry, so loop structure stays visible.
    """
    found = []
    for words in simple_commands(text):
        while words and words[0] in RESERVED:
            found.append([words[0]])
            words = words[1:]
        argv = unwrap(words)
        if not argv:
            continue
        found.append(argv)
        if os.path.basename(argv[0]) in SHELLS:
            for position, option in enumerate(argv[1:-1], start=1):
                if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", option):
                    found.extend(invocations(argv[position + 1]))
                    break
    return found


def git_command(argv):
    """(subcommand, its arguments, hooks path moved) for a git invocation."""
    if os.path.basename(argv[0]) != "git":
        return None
    valued = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
    index, hooks_moved = 1, False
    while index < len(argv) and argv[index].startswith("-"):
        option = argv[index]
        value = argv[index + 1] if index + 1 < len(argv) else ""
        if option == "-c" and value.lower().startswith("core.hookspath"):
            hooks_moved = True
        index += 2 if option in valued else 1
    if index >= len(argv):
        return None
    return argv[index], argv[index + 1 :], hooks_moved


def bd_guard(commands, **_):
    """bd field replace-writes."""
    replace_flags = {"--notes", "--design", "--description", "-d"}
    for argv in commands:
        if os.path.basename(argv[0]) != "bd" or argv[1:2] != ["update"]:
            continue
        for option in argv[2:]:
            if option in replace_flags or any(
                option.startswith(flag + "=") for flag in replace_flags
            ):
                return "bd update replace-writes blocked: use --append-notes for note history, --design-file or --body-file for file-backed updates, or read-modify-write when replacing a field is intentional."
    return None


def install_guard(commands, **_):
    """Imperative package installs."""
    for argv in commands:
        name, rest = os.path.basename(argv[0]), argv[1:]
        if (
            name == "nix"
            and rest[:1] == ["profile"]
            and rest[1:2]
            and rest[1] in {"install", "add", "remove"}
            or name == "cargo"
            and rest[:1] == ["install"]
            or name in {"pip", "pip3"}
            and rest[:1] == ["install"]
            or name == "npm"
            and rest[:1] in (["install"], ["i"])
            and {"-g", "--global"} & set(rest)
        ):
            return "Use declarative config instead of imperative install"
    return None


def force_push_guard(commands, **_):
    """Bare force-push; --force-with-lease and --force-if-includes stay allowed."""
    for argv in commands:
        git = git_command(argv)
        if git and git[0] == "push" and {"-f", "--force"} & set(git[1]):
            return "Bare force-push blocked — use --force-with-lease or --force-if-includes"
    return None


def git_guard(commands, **_):
    """Hook bypass and checkout-wide stashes.

    `--no-verify`, `commit -n`, and `-c core.hooksPath=...` skip the
    repository's commit and push gates; the answer to a failing hook is fixing
    what it reports. A `git stash` without a pathspec sweeps every uncommitted
    change in the checkout, including other agents' and the operator's, into
    one entry. Commit work on a branch, or stash only named paths.
    """
    hooked = {"commit", "push", "merge", "rebase", "am", "cherry-pick", "revert"}
    for argv in commands:
        git = git_command(argv)
        if git is None:
            continue
        subcommand, rest, hooks_moved = git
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


def poll_guard(commands, command, background, harness, **_):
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
    if background or re.search(r"#\s*poll-ok:\s*\S", command):
        return None
    # A sleep inside a loop body: between a loop's `do` and its `done`.
    loops = []
    for argv in commands:
        word = argv[0]
        if word in {"while", "until", "for", "select"}:
            loops.append(False)
        elif word == "do" and loops:
            loops[-1] = True
        elif word == "done" and loops:
            loops.pop()
        elif (
            os.path.basename(word) == "sleep"
            and any(loops)
            and argv[1:2]
            and argv[1][:1].isdigit()
        ):
            return (
                "Foreground polling loop blocked: every round re-reads the whole context. "
                + POLL_ADVICE[harness]
                + " If a short, bounded foreground poll is genuinely needed, add a comment '# poll-ok: <reason>' to the command."
            )
    return None


def bootloader_lock_guard(commands, **_):
    """Bootloader re-lock on the Redmi Note 11 (spes/spesn).

    The phone runs a custom ROM on an unlocked bootloader. Relocking makes the
    bootloader demand Xiaomi-signed vbmeta/boot, so the device neither boots
    nor accepts unsigned flashes: a hard brick recoverable only through EDL
    9008 with an authorized Mi account, which this operator does not have.
    Relock is legitimate only after restoring the full stock HyperOS fastboot
    ROM and confirming it boots green; that path is deliberately not carved
    out here, and its override is running the command outside an agent
    session. 'flashing unlock' stays allowed. Only a fastboot invocation at
    command position counts, so prose mentioning it is not caught.
    """
    for argv in commands:
        if os.path.basename(argv[0]) != "fastboot":
            continue
        pairs = set(zip(argv[1:], argv[2:], strict=False))
        if pairs & {
            ("flashing", "lock"),
            ("flashing", "lock_critical"),
            ("oem", "lock"),
        }:
            return "Bootloader relock blocked: this device runs a custom ROM on an unlocked bootloader, so locking makes it demand Xiaomi-signed boot images it does not have -- it will neither boot nor accept flashes, which is a hard brick needing EDL 9008 + an authorized Mi account. Relock is only safe after restoring the full stock HyperOS fastboot ROM and confirming it boots green. If that is genuinely what you are doing, run the lock command outside an agent session."
    return None


def pool_control_guard(commands, command, **_):
    """Shared job pools: pausing, resuming, resizing or emptying one stalls every other agent's work.

    `agentctl pools apply` only restores the declared widths, so it is allowed."""
    if "SINNIX_POOL_CONTROL=1" in command:
        return None
    for argv in commands:
        if os.path.basename(argv[0]) != "pueue" or len(argv) < 2:
            continue
        action, rest = argv[1], argv[2:]
        if action in {"pause", "start", "parallel", "clean", "reset"} or (
            action == "kill"
            and any(
                option in {"-g", "--group", "-a", "--all"}
                or option.startswith("--group=")
                for option in rest
            )
        ):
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
        background = args.get("IsDaemon") is True or args.get("RunPersistent") is True
    else:
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            tool_input = {}
        command = tool_input.get("command") or ""
        background = tool_input.get("run_in_background") in (True, "true")
    if not isinstance(command, str):
        return
    try:
        commands = invocations(command)
    except (ValueError, RecursionError):
        commands = []  # the shell will reject it too
    context = {
        "harness": harness,
        "command": command,
        "commands": commands,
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
