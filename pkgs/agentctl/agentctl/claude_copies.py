"""Copies of hosted Claude sessions in Claude's own local history.

Claude documents one way to get the conversation of a hosted session:
``claude --teleport`` loads it into a local one. The client then writes it to its
history like any other, as ``projects/PROJECT/LOCAL_ID.jsonl``, where PROJECT is
the path of the checkout. The records that come from the hosted session have
``remoteSourced`` there, the others are local. Only the clones that were made for
such copies are searched, because the whole history is very large.

A copy is never proof of the whole conversation. It can begin at the last
compaction, which the client says, and it can lack a message, which it does not
say. So each one is compared with the messages that the provider confirmed. The
copies of one session complement each other: their records are the same by UUID.

Nothing here starts a client. `claude_teleport` does.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sinnix_lib.files import open_regular

from .cloud_archive import Content, Log, Unbound, Unread
from .cloud_receipts import CLAUDE_SESSION, CLAUDE_URL, canonical
from .cloud_submissions import Submission, matches, plain
from .codex_streams import lines, whole_lines
from .operator_view import parse_stamp

METHOD = "claude-teleport"
# Every hosted record has this name as a key. In the text of a conversation the
# quotes around it would be escaped.
MARK = b'"remoteSourced"'
COMPACTED = "Loaded from the session's last compaction"
# A message that arrived during a turn can be there only as a queued command.
# The same kind of record also holds notices of the harness, which nobody wrote.
QUEUED, WRITTEN, NOTICE = "queued_command", "prompt", "task-notification"
BOUND = "remote_session_change"
# The client's own count for a session, in a record of the type "cost-state".
SPENT = ("totalCostUSD", "totalAPIDuration", "modelUsage")
# What a record says, apart from the names and times that a client adds to it.
SAID = (
    *("message", "content", "attachment", "toolUseResult"),
    *("summary", "compactMetadata"),
)

Said = dict[str, tuple[str, str]]  # by UUID: when, and the text


@dataclass(frozen=True)
class Copy:
    """What one file of the local history says of a hosted session."""

    sessions: tuple[str, ...]
    hosted: int
    local: int
    damaged: int
    answered_here: bool  # a model answered in the local session
    spent: bool  # the client counted a use of a model for the local session
    history: str  # the same for two copies with the same hosted records
    first: datetime | None
    last: datetime | None
    made: datetime | None
    ended: bool  # its last turn has an answer, and no message waits after it
    compacted: bool
    dropped_tokens: int | None
    version: str | None
    # What people wrote. A summary repeats it, and is not the original.
    said: Said
    queued: Said
    unknown_modes: Mapping[str, int]


def read(records: Iterable[bytes]) -> Copy:
    sessions: dict[str, None] = {}
    said: Said = {}
    queued: Said = {}
    modes: Counter[str] = Counter()
    history = hashlib.sha256()
    times: list[datetime] = []
    here: list[datetime] = []
    counts = Counter[str]()
    begins = dropped = version = None
    noted = ended = False
    for raw in records:
        record = _object(raw)
        if record is None:
            counts["damaged"] += 1
            continue
        kind, subtype = record.get("type"), record.get("subtype")
        noted = noted or (
            kind == "system" and str(record.get("content")).startswith(COMPACTED)
        )
        boundary = subtype == "compact_boundary"
        if boundary and dropped is None:
            dropped = _dropped(record.get("compactMetadata"))
        stamp = record.get("timestamp")
        at = parse_stamp(stamp) if isinstance(stamp, str) else None
        if record.get("remoteSourced") is not True:
            counts["local"] += 1
            counts["answers"] += kind == "assistant"
            counts["spent"] += any(record.get(one) for one in SPENT)
            here += [at] if at else []
            version = version or record.get("version")
            continue
        counts["hosted"] += 1
        times += [at] if at else []
        attachment = record.get("attachment")
        attachment = attachment if isinstance(attachment, dict) else {}
        attached = attachment.get("type")
        if attached == BOUND:
            sessions[_named(attachment)] = None
            continue
        if kind not in ("user", "assistant", "attachment") and not boundary:
            continue
        summary = record.get("isCompactSummary") is True
        begins = begins or ("compaction" if boundary or summary else "message")
        name = record.get("uuid")
        what = [name, kind, subtype, *(record.get(one) for one in SAID)]
        one = json.dumps(what, sort_keys=True).encode()
        history.update(one + b"\n")
        if not isinstance(name, str):
            name = hashlib.sha256(one).hexdigest()
        if attached == QUEUED:
            mode = attachment.get("commandMode")
            if mode == WRITTEN:
                ended = False
                _add(queued, name, stamp, attachment.get("prompt"))
            elif mode != NOTICE:
                known = isinstance(mode, str) and re.fullmatch(r"[\w-]{1,40}", mode)
                modes[mode if known else "none"] += 1
        message = record.get("message")
        message = message if isinstance(message, dict) else {}
        if kind == "user" and not summary:
            _add(said, name, stamp, message.get("content"))
        if kind != "attachment" and record.get("isSidechain") is not True:
            ended = kind == "assistant" and not _calls(message.get("content"))
    last = max(times, default=None)
    return Copy(
        sessions=tuple(sessions),
        hosted=counts["hosted"],
        local=counts["local"],
        damaged=counts["damaged"],
        answered_here=counts["answers"] > 0,
        spent=counts["spent"] > 0,
        history=history.hexdigest(),
        first=min(times, default=None),
        last=last,
        # A local record can be older than the copy, but not than what it copied.
        made=min((at for at in here if last is None or at >= last), default=None),
        ended=ended,
        compacted=noted or begins == "compaction",
        dropped_tokens=dropped,
        version=version if isinstance(version, str) else None,
        said=said,
        queued=queued,
        unknown_modes=dict(modes),
    )


def of(log: Log) -> Copy:
    """The copy in this log."""
    return read(log.content.bytes().splitlines(keepends=True))


def _object(raw: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _calls(content: object) -> bool:
    """Whether this answer asks for a tool, so that the turn goes on after it."""
    blocks = content if isinstance(content, list) else []
    return any(
        isinstance(one, dict) and one.get("type") == "tool_use" for one in blocks
    )


def _dropped(about: object) -> int | None:
    count = about.get("cumulativeDroppedTokens") if isinstance(about, dict) else None
    return count if type(count) is int else None


def _named(attachment: Mapping[str, Any]) -> str:
    """The hosted session of this address, or none that anybody could know."""
    match = CLAUDE_URL.fullmatch(str(attachment.get("url")))
    if not match or not CLAUDE_SESSION.fullmatch(match[1]):
        return ""
    return canonical("claude", match[1])


def _add(messages: Said, name: str, stamp: object, content: object) -> None:
    """Take the text of a message, which is a string or a list of blocks."""
    if isinstance(content, list):
        content = "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )
    if isinstance(content, str) and (text := plain(content)):
        messages[name] = str(stamp or ""), text


def messages(copies: Iterable[Copy]) -> list[str]:
    """What people wrote in these copies of one session, each message once.

    A queued message is often there a second time as a message of its own.
    """
    said: Said = {}
    queued: Said = {}
    for copy in copies:
        said |= copy.said
        queued |= copy.queued
    mirrors = Counter(text for _, text in said.values())
    alone = []
    for one in queued.values():
        if mirrors[one[1]]:
            mirrors[one[1]] -= 1
        else:
            alone.append(one)
    return [text for _, text in sorted([*said.values(), *alone])]


def absent(
    submissions: Sequence[Submission],
    copies: Sequence[Copy],
    seen: datetime | None = None,
) -> int:
    """How many messages from before the last copy are in none of them.

    ``seen`` is when one more copy had only what one of these has.
    """
    ends = [end for copy in copies if (end := copy.made or copy.last)]
    ends += [seen] if seen else []
    before = [one for one in submissions if ends and one.queued <= max(ends)]
    return matches(before, messages(copies)).count(None)


# --- one file as a log ---


def log(path: Path, sent: Callable[[str], Iterable[Submission]]) -> tuple[Log, Copy]:
    """This file, if its hosted records name exactly one session.

    ``sent`` gives the messages to a session that its provider confirmed, as far
    as they are known now.
    """
    size = whole_lines(path)
    copy = read(lines(path, size))
    changed = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    if not copy.hosted:
        raise Unread("no_hosted_records")
    session = copy.sessions[0] if len(copy.sessions) == 1 else ""
    end = copy.made or copy.last
    before = [one for one in sent(session) if session and end and one.queued <= end]
    how = matches(before, messages([copy]))
    lost = None in how or copy.damaged
    found = Log(
        "claude",
        session,
        copy.made or max(filter(None, (copy.last, changed))),
        ".jsonl",
        Content.of_file(path, size),
        {
            "client": copy.version and {"name": "claude-code", "version": copy.version},
            "method": METHOD,
            "completeness": {
                "start": "missing" if copy.compacted else "unknown",
                "middle": "missing" if lost else "unknown",
                "end": "unknown",
            },
            "evidence": ". ".join(_evidence(copy, before, how)) + ".",
        },
    )
    if len(copy.sessions) > 1:
        raise Unbound("names_two_sessions", found)
    if not session:
        raise Unbound("names_no_session", found)
    return found, copy


def _evidence(
    copy: Copy, sent: Sequence[Submission], how: Sequence[str | None]
) -> list[str]:
    said = [
        "A local copy that claude --teleport made",
        f"{copy.hosted} records have remoteSourced and belong to the hosted session, "
        f"{copy.local} are local",
    ]
    if len(copy.sessions) == 1 and copy.sessions[0]:
        said.append("One of the hosted records has the address of this session")
    if copy.answered_here:
        said.append("The conversation went on in the local session")
    if not copy.ended:
        said.append("The hosted records end within a turn")
    if copy.compacted:
        text = "It starts at a compaction, so what was summarized is missing"
        if copy.dropped_tokens is not None:
            text += f" ({copy.dropped_tokens} tokens)"
        said.append(text)
    else:
        said.append(
            "The client reported no gap, which does not prove that there is none"
        )
    if sent:
        text = (
            f"Of {len(sent)} messages that the provider confirmed before the copy, "
            f"{how.count('equal')} are in it, {how.count('contained')} stand inside "
            f"a longer message and {how.count(None)} are absent"
        )
        older = sum(
            found is None and copy.first is not None and one.queued < copy.first
            for one, found in zip(sent, how, strict=True)
        )
        if older:
            text += f" ({older} of these from before its first record)"
        said.append(text)
    if copy.damaged:
        said.append(f"{copy.damaged} lines cannot be read")
    if copy.unknown_modes:
        kinds = ", ".join(f"{name} {n}" for name, n in copy.unknown_modes.items())
        said.append(f"Queued commands of unknown kinds are no messages: {kinds}")
    if copy.made is None:
        said.append("Nothing in it says when it was made; the time is that of the file")
    return said


# --- the search ---


def project(checkout: Path) -> str:
    """The folder that Claude gives to the conversations in this directory."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(checkout))


@dataclass
class History:
    """The conversations in clones below these directories, read where they are new.

    For each file ``places`` has the inode, the size and the time of the last
    change, the end of the last whole line that was examined, and the end of the
    last one with a hosted record. It outlives the run.
    """

    root: Path
    clones: Sequence[Path]
    places: dict[str, list[int]] = field(default_factory=dict)

    def files(self) -> list[tuple[str, os.stat_result]]:
        """These conversations, those first that changed last."""
        below = tuple(f"{project(one)}-" for one in self.clones)
        found = []
        # If it was never there, no client ran here. If it is gone, that is an error.
        there = below and (self.places or self.root.exists())
        for folder in self.root.iterdir() if there else ():
            if not f"{folder.name}-".startswith(below):
                continue
            for path in folder.glob("*.jsonl"):
                try:
                    state = path.stat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(state.st_mode):
                    found.append((f"{folder.name}/{path.name}", state))
        for gone in self.places.keys() - {name for name, _ in found}:
            del self.places[gone]
        return sorted(found, key=lambda one: one[1].st_mtime_ns, reverse=True)

    def hosted(self, name: str, state: os.stat_result) -> int:
        """Where the last hosted record of this file ends, or 0 without one."""
        now = [state.st_ino, state.st_size, state.st_mtime_ns]
        old = self.places.get(name)
        if old and old[:3] == now:
            return old[4]
        end = last = 0
        if old and old[0] == now[0] and old[3] <= now[1]:  # it has only grown
            end, last = old[3], old[4]
        with open_regular(self.root / name) as stream:
            stream.seek(end)
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                end += len(line)
                if MARK in line:
                    last = end
        self.places[name] = [*now, end, last]
        return last
