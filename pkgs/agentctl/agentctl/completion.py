"""Shell adapters share the parser and read-only dynamic candidates."""

from __future__ import annotations

import argparse
from pathlib import Path

from . import agents
from .config import load_config, resolve_project


def script(shell):
    # __complete prints one candidate per line as VALUE<TAB>DESCRIPTION;
    # zsh shows the description beside each value, bash keeps the value.
    if shell == "zsh":
        return """#compdef agentctl
_agentctl() {
    local -a described plain
    local line value text
    while IFS= read -r line; do
        [[ -n $line ]] || continue
        value=${line%%$'\\t'*}
        if [[ $line == *$'\\t'* ]]; then
            text=${line#*$'\\t'}
            described+=("${value//:/\\\\:}:$text")
        else
            plain+=("$value")
        fi
    done < <(command agentctl __complete "${words[@]:1:$((CURRENT-1))}" 2>/dev/null)
    if (( $#described + $#plain )); then
        (( $#described )) && _describe -t agentctl agentctl described
        (( $#plain )) && compadd -a plain
    else
        _files
    fi
}
if [[ $ZSH_EVAL_CONTEXT == *:loadautofunc* || $funcstack[1] == _agentctl ]]; then
    _agentctl "$@"
else
    compdef _agentctl agentctl
fi
"""
    return """_agentctl() {
    local candidate
    COMPREPLY=()
    while IFS= read -r candidate; do
        candidate=${candidate%%$'\\t'*}
        [[ $candidate == "${COMP_WORDS[COMP_CWORD]}"* ]] && COMPREPLY+=("$candidate")
    done < <(command agentctl __complete "${COMP_WORDS[@]:1:COMP_CWORD-1}" "${COMP_WORDS[COMP_CWORD]}" 2>/dev/null)
}
complete -o default -F _agentctl agentctl
"""


MAX_DESCRIPTION = 90


def expand(words):
    for i, word in enumerate(words):
        if i and words[i - 1] == "--config":
            continue
        if word in agents.SHORTCUTS:
            return [*words[:i], "agent", *words[i:]]
        if not word.startswith("-"):
            break
    return words


def _choices(parser):
    return next(
        (
            a.choices
            for a in parser._actions
            if isinstance(a, argparse._SubParsersAction)
        ),
        {},
    )


def _summaries(parser):
    """Each subcommand with its one-line help."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            # An alias shares its parser with the named command and its help.
            by_parser = {}
            for choice in action._choices_actions:
                name = choice.dest.split(" ", 1)[0]
                by_parser[id(action.choices[name])] = choice.help or ""
            return {
                name: by_parser.get(id(child), "")
                for name, child in action.choices.items()
            }
    return {}


def _options(parser):
    described = {}
    for flag, action in parser._option_string_actions.items():
        text = action.help if action.help is not argparse.SUPPRESS else ""
        if action.metavar and action.nargs != 0:
            text = f"{action.metavar}: {text}" if text else str(action.metavar)
        described[flag] = text or ""
    return described


def _owners():
    return {
        row[
            "owner"
        ]: f"{row.get('state', '')} · {row.get('harness', '')} · {row.get('cwd', '')}"
        for row in agents.observed(agents.inventory())
    }


def _projects(config):
    return {row["id"]: row.get("root", "") for row in config.catalog().list()}


def scan(parser, words):
    """Read partial argv without invoking actions or exiting on bad input."""
    path = []
    positionals = []
    pending = None
    opts = {}
    for word in expand(words):
        if pending:
            opts[pending.dest] = word
            pending = None
        elif word == "--":
            break
        elif word.startswith("-"):
            flag, sep, value = word.partition("=")
            action = parser._option_string_actions.get(flag)
            if action and action.nargs == 0:
                opts[action.dest] = True
            elif action:
                if sep:
                    opts[action.dest] = value
                else:
                    pending = action
        elif word in _choices(parser):
            parser = _choices(parser)[word]
            path.append(word)
        else:
            positionals.append(word)
    return parser, path, positionals, pending, opts


def candidates(parser, words):
    """Completions for the last word: each value with a short description."""
    root = parser
    prefix = words[-1] if words else ""
    if "--" in words[:-1]:
        return {}
    parser, path, positionals, pending, opts = scan(parser, words[:-1])
    if pending and pending.dest != "project":
        return dict.fromkeys(pending.choices or [], "")
    if prefix.startswith("-"):
        return _options(parser)
    if not pending and _choices(parser):
        described = _summaries(parser)
        if not path:
            shortcuts = _summaries(_choices(root)["agent"])
            described.update(
                {
                    name: f"(agent {name}) {shortcuts.get(name, '')}"
                    for name in agents.SHORTCUTS
                }
            )
        return described
    if (
        path in (["agent", "peek"], ["agent", "watch"], ["agent", "attach"])
        and not positionals
    ):
        return _owners()
    if path == ["project", "path"] and len(positionals) == 1 and not pending:
        return dict.fromkeys(agents.PATH_KINDS, "")
    config = load_config(Path(opts["config"]) if "config" in opts else None)
    if path == ["job", "start"] and not pending and ("project" in opts or positionals):
        project = resolve_project(config, opts.get("project") or positionals[0])
        return {op.name: op.description for op in project.operations}
    if (
        pending
        or path == ["project", "instructions"]
        or (
            not positionals
            and path
            in (
                ["project", "get"],
                ["project", "path"],
                ["project", "operations"],
                ["worktree", "clean"],
                ["agent", "start"],
                ["cloud", "claude"],
                ["cloud", "codex"],
                ["cloud", "discover"],
                ["cloud", "result"],
                ["job", "start"],
            )
        )
    ):
        return _projects(config)
    return {}


def complete(parser, words):
    try:
        for value, text in candidates(parser, words).items():
            text = " ".join(str(text or "").split())
            if len(text) > MAX_DESCRIPTION:
                text = text[: MAX_DESCRIPTION - 1].rstrip() + "…"
            print(f"{value}\t{text}" if text else value)
    except (KeyError, ValueError, OSError):
        pass
    return 0
