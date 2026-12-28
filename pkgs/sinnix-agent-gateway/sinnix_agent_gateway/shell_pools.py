"""Which AgentCTL pool a `shell.run` command is queued in.

A directly launched agent CLI starts an independent session, which pressure
relief must not kill; it goes to `codex`. AgentCTL owner launches and status reads
also run independently. Other scripts and wrappers are disposable. Callers
that want an independent session inside a script use `agents.start` or a
declared agent operation instead. The helper invocations mirror the ones the
agent launcher itself exempts (modules/features/dev/agents/backends.nix).

Nothing is refused here: a pool is a placement, not a permission.
"""

from __future__ import annotations

import shlex
from pathlib import PurePosixPath
from typing import Literal

Group = Literal["disposable", "codex"]

AGENT_CLIS = frozenset({"claude", "codex", "pi"})
_HELPER_FIRST = frozenset({"--version", "--help"})
_HELPER_PREFIXES = {"codex": (("app-server", "proxy"),)}


def _control(argv: list[str]) -> list[str] | None:
    """Recognize one host command, never a shell expression or a build."""
    if len(argv) == 3 and argv[:2] == ["bash", "-c"]:
        # Clients also send one quoted command. Only accept a lossless
        # round trip: pipes, substitutions, redirections and extra commands
        # would have to be quoted as literal arguments.
        try:
            words = shlex.split(argv[2])
        except ValueError:
            return None
        if shlex.join(words) != argv[2]:
            return None
        argv = words
    if argv[:1] != ["agentctl"]:
        return None
    if argv[1:2] == ["cloud"]:
        return argv
    args = argv[1:]
    if args[:1] == ["agent"]:
        args = args[1:]
    if args and args[0] in {"start", "ls", "peek", "identify"}:
        return argv
    if argv[1:2] == ["job"] and argv[2:3] in (["list"], ["get"]):
        return argv
    return None


def placement(argv: list[str]) -> tuple[Group, list[str] | None]:
    """Choose the pool and any direct host invocation together."""
    if control := _control(argv):
        return "codex", control
    program = PurePosixPath(argv[0]).name if argv else ""
    if program not in AGENT_CLIS:
        return "disposable", None
    rest = argv[1:]
    if rest[:1] and rest[0] in _HELPER_FIRST:
        return "disposable", None
    for prefix in _HELPER_PREFIXES.get(program, ()):
        if tuple(rest[: len(prefix)]) == prefix:
            return "disposable", None
    return "codex", None
