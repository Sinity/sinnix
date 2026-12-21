"""Which AgentCTL pool a `shell.run` command is queued in.

A directly launched agent CLI starts an independent session, which pressure
relief must not kill; it goes to `codex`. Everything else, including scripts
and wrappers that may launch an agent somewhere inside, is disposable. Callers
that want an independent session inside a script use `agents.start` or a
declared agent operation instead. The helper invocations mirror the ones the
agent launcher itself exempts (modules/features/dev/agents/backends.nix).

Nothing is refused here: a pool is a placement, not a permission.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Literal

Group = Literal["disposable", "codex"]

GROUPS: frozenset[str] = frozenset({"disposable", "codex"})

AGENT_CLIS = frozenset({"claude", "codex", "pi"})
_HELPER_FIRST = frozenset({"--version", "--help"})
_HELPER_PREFIXES = {"codex": (("app-server", "proxy"),)}


def group(argv: list[str]) -> Group:
    program = PurePosixPath(argv[0]).name if argv else ""
    if program not in AGENT_CLIS:
        return "disposable"
    rest = argv[1:]
    if rest[:1] and rest[0] in _HELPER_FIRST:
        return "disposable"
    for prefix in _HELPER_PREFIXES.get(program, ()):
        if tuple(rest[: len(prefix)]) == prefix:
            return "disposable"
    return "codex"
