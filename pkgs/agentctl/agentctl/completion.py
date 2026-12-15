"""Shell adapters share the parser and read-only dynamic candidates."""

from __future__ import annotations

import argparse
from pathlib import Path

from . import agents
from .config import load_config, resolve_project


def script(shell):
    if shell == "zsh":
        return """#compdef agentctl
_agentctl() {
    local -a suggestions
    suggestions=("${(@f)$(command agentctl __complete "${words[@]:1:$((CURRENT-1))}" 2>/dev/null)}")
    if [[ -n $suggestions[1] ]]; then
        compadd -a suggestions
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
        [[ $candidate == "${COMP_WORDS[COMP_CWORD]}"* ]] && COMPREPLY+=("$candidate")
    done < <(command agentctl __complete "${COMP_WORDS[@]:1:COMP_CWORD-1}" "${COMP_WORDS[COMP_CWORD]}" 2>/dev/null)
}
complete -o default -F _agentctl agentctl
"""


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


def candidates(parser, words):
    prefix = words[-1] if words else ""
    path = []
    positionals = []
    pending = None
    opts = {}
    for word in expand(words[:-1]):
        if pending:
            opts[pending.dest] = word
            pending = None
        elif word == "--":
            return []
        elif word.startswith("-"):
            flag, sep, value = word.partition("=")
            action = parser._option_string_actions.get(flag)
            if action and action.nargs != 0:
                if sep:
                    opts[action.dest] = value
                else:
                    pending = action
        elif word in _choices(parser):
            parser = _choices(parser)[word]
            path.append(word)
        else:
            positionals.append(word)
    if pending and pending.dest != "project":
        return pending.choices or []
    if prefix.startswith("-"):
        return parser._option_string_actions.keys()
    if not pending and _choices(parser):
        return [*_choices(parser), *(agents.SHORTCUTS if not path else ())]
    if (
        path in (["agent", "peek"], ["agent", "watch"], ["agent", "attach"])
        and not positionals
    ):
        return [row["owner"] for row in agents.inventory()]
    if path == ["project", "path"] and len(positionals) == 1 and not pending:
        return agents.PATH_KINDS
    config = load_config(Path(opts["config"]) if "config" in opts else None)
    if path == ["job", "start"] and not pending and ("project" in opts or positionals):
        project = resolve_project(config, opts.get("project") or positionals[0])
        return [op.name for op in project.operations]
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
                ["job", "start"],
            )
        )
    ):
        return [row["id"] for row in config.catalog().list()]
    return []


def complete(parser, words):
    try:
        for choice in candidates(parser, words):
            print(choice)
    except (KeyError, ValueError, OSError):
        pass
    return 0
