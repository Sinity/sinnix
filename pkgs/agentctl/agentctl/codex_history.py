"""The stored history of a Codex Cloud thread, with the tool calls inside it.

`codex-cloud-history` (pkgs/codex-cloud-history) reads it from the provider with
the pinned client library and the login of the normal client. This module runs it
for one thread and takes only a complete history of exactly that thread. One
reading gives up to three private files, each one JSON object on one line:

- ``codex-typed-history/1``: turns and entries in the provider's order. An entry
  for which the library has no type stays in its place as ``unsupported``.
- ``codex-cloud-opaque-tools/1``: the provider's own record of each tool call
  among those, undecoded.
- ``codex-mcp-observed/1``: what the MCP calls among these say. The provider does
  not document their fields, so a record of any other shape is refused and
  counted. The undecoded one remains for a better decoder.

A tool record names its entry by position. It therefore belongs to one history
file only, and its description names that file as ``base_digest``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import struct
import subprocess
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .cloud_archive import Content, Log, Unread

# The release whose types decode a history (`version` in the package). A history
# from another one can lack what this module does not know of.
VERSION = "rust-v0.180.0"
HISTORY = "codex-typed-history/1"
TOOLS = "codex-cloud-opaque-tools/1"
CALLS = "codex-mcp-observed/1"
METHOD = "codex-typed-history"
KINDS = frozenset(
    {"command", "file_change", "user", "assistant", "not_exported", "unsupported"}
)
_REASON = re.compile(r"[a-z_]{1,40}")


@dataclass(frozen=True)
class Entry:
    """Where an entry stands in time, and what kind it is."""

    turn_id: str
    started: int | None
    completed: int | None
    kind: str
    category: str | None


@dataclass(frozen=True)
class History:
    """What has to be known of a typed history to describe it and to bind to it."""

    session_id: str
    version: str
    turns: int
    entries: tuple[Entry, ...]
    running: bool


def typed(raw: bytes) -> History:
    """The history in these bytes. Any other content is a `ValueError`."""
    try:
        record = json.loads(raw)
        if record["schema"] != HISTORY or record["provider"] != "codex":
            raise ValueError("another kind of file")
        entries = tuple(_entry(one) for one in record["items"])
        turns = [_text(turn["id"]) for turn in record["turns"]]
        states = {_text(turn["status"]) for turn in record["turns"]}
        if not entries or len(set(turns)) != len(turns):
            raise ValueError("no entries, or a turn twice")
        return History(
            _text(record["session_id"]),
            _text(record["version"]),
            len(turns),
            entries,
            "InProgress" in states,
        )
    except (KeyError, TypeError, RecursionError) as error:
        raise ValueError("not a typed history") from error


def user_messages(raw: bytes) -> list[str]:
    """The text of each user message in a typed history, in its order."""
    items = [one["item"] for one in json.loads(raw)["items"]]
    return [
        "\n".join(part["text"] for part in item["content"] if "text" in part)
        for item in items
        if item["type"] == "user"
    ]


def _entry(one: dict[str, Any]) -> Entry:
    item, category = one["item"], one.get("unsupported_category")
    kind = _text(item["type"])
    if kind not in KINDS or (kind != "unsupported" and not _text(item["id"])):
        raise ValueError("an entry of an unknown kind")
    if category is not None and (kind != "unsupported" or not _text(category)):
        raise ValueError("a category in the wrong place")
    return Entry(*_place(one), kind, category)


def _place(one: dict[str, Any]) -> tuple[str, int | None, int | None]:
    times = one["started_at_ms"], one["completed_at_ms"]
    if any(time is not None and type(time) is not int for time in times):
        raise ValueError("a time that is no number")
    return _text(one["turn_id"]), *times


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("not a text")
    return value


# --- tool calls ---


def records(raw: bytes, schema: str) -> tuple[str, list[dict[str, Any]]]:
    """The session and the records of a tool file of this schema."""
    try:
        value = json.loads(raw)
        if value["schema"] != schema or value.get("provider", "codex") != "codex":
            raise ValueError("another kind of file")
        found = value["items"]
        if not isinstance(found, list) or not all(isinstance(x, dict) for x in found):
            raise ValueError("no list of records")
        return _text(value["session_id"]), found
    except (KeyError, TypeError, AttributeError, RecursionError) as error:
        raise ValueError("not a tool file") from error


def fits(tools: Iterable[dict[str, Any]], history: History) -> bool:
    """Whether every record stands at its own untyped entry of this history."""
    taken = set()
    for tool in tools:
        ordinal, category = tool.get("ordinal"), tool.get("category")
        if (
            type(ordinal) is not int
            or not 0 <= ordinal < len(history.entries)
            or ordinal in taken
        ):
            return False
        taken.add(ordinal)
        entry = history.entries[ordinal]
        try:
            place = _place(tool)
        except (KeyError, TypeError, ValueError):
            return False
        if entry.kind != "unsupported" or place != (
            entry.turn_id,
            entry.started,
            entry.completed,
        ):
            return False
        # Two calls of one turn can lack their times. The kind tells more of them
        # apart, where both files have it.
        if category and entry.category and category != entry.category:
            return False
    return True


def observed(tools: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """The MCP calls that could be read, and how many had another shape."""
    calls, refused = [], 0
    for tool in tools:
        if tool["category"] != "mcp":
            continue
        try:
            data = base64.b64decode(tool["provider_tool_base64"], validate=True)
            call = _call(data)
        except ValueError:
            refused += 1
            continue
        same = "turn_id", "ordinal", "category", "started_at_ms", "completed_at_ms"
        record = {name: tool[name] for name in same}
        digest = hashlib.sha256(data).hexdigest()
        calls.append(record | {"bytes": len(data), "tool_sha256": digest} | call)
    return calls, refused


Field = tuple[int, int, Any]  # number, wire type and value


def _varint(data: bytes, at: int) -> tuple[int, int]:
    number = 0
    for shift in range(0, 70, 7):
        if at >= len(data):
            break
        byte, at = data[at], at + 1
        number |= (byte & 127) << shift
        if byte < 128:
            return number, at
    raise ValueError("a number without an end")


def _parse(data: bytes) -> list[Field]:
    """The fields of one protobuf message, in order."""
    found, at = [], 0
    while at < len(data):
        key, at = _varint(data, at)
        number, wire = key >> 3, key & 7
        if number == 0:
            raise ValueError("no field number")
        if wire == 0:
            value, at = _varint(data, at)
        else:
            if wire == 2:
                size, at = _varint(data, at)
            elif wire in (1, 5):
                size = 8 if wire == 1 else 4
            else:
                raise ValueError("an unknown wire type")
            if at + size > len(data):
                raise ValueError("a field without its end")
            value, at = data[at : at + size], at + size
        found.append((number, wire, value))
    return found


def _fields(data: bytes) -> dict[int, bytes]:
    """The fields that hold bytes. None of any type may come twice."""
    found = _parse(data)
    if len({number for number, _, _ in found}) != len(found):
        raise ValueError("a field twice")
    return {number: value for number, wire, value in found if wire == 2}


def _need(fields: dict[int, bytes], number: int) -> bytes:
    if number not in fields:
        raise ValueError("a field is missing")
    return fields[number]


def _members(data: bytes) -> list[bytes]:
    """The members of a list or map message, which has no other field."""
    found = _parse(data)
    if any((number, wire) != (1, 2) for number, wire, _ in found):
        raise ValueError("not a list")
    return [value for _, _, value in found]


def _value(data: bytes, depth: int = 0) -> Any:
    """A `google.protobuf.Value`: any JSON value, in exactly one field."""
    if depth > 64:
        raise ValueError("too deep")
    found = _parse(data)
    if len(found) != 1:
        raise ValueError("not one value")
    number, wire, value = found[0]
    match number, wire:
        case (1, 0) if value == 0:
            return None
        case (2, 1) if math.isfinite(one := struct.unpack("<d", value)[0]):
            return one
        case (3, 2):
            return value.decode()
        case (4, 0) if value in (0, 1):
            return bool(value)
        case (5, 2):
            result = {}
            for member in _members(value):
                pair = _fields(member)
                key = _need(pair, 1).decode()
                if len(pair) != 2 or key in result:
                    raise ValueError("not a map")
                result[key] = _value(_need(pair, 2), depth + 1)
            return result
        case (6, 2):
            return [_value(member, depth + 1) for member in _members(value)]
    raise ValueError("not a value")


def _call(data: bytes) -> dict[str, Any]:
    """One MCP call. The meaning of its fields is inferred from real records."""
    call = _fields(data)
    server, tool = _need(call, 11).decode(), _need(call, 13).decode()
    label = _need(_fields(_need(call, 1)), 1).decode()
    if server != "codex_apps" or not tool.endswith(label):
        raise ValueError("another kind of call")
    arguments = _value(_need(call, 2))
    result = _fields(_need(call, 10))
    content = [_value(block) for block in _members(_need(result, 2))]
    if (
        not isinstance(arguments, dict)
        or not content
        or not all(
            isinstance(block, dict) and isinstance(block.get("type"), str)
            for block in content
        )
    ):
        raise ValueError("an unknown content")
    return {
        "server": server,
        "tool": tool,
        "tool_label": label,
        "candidate_id": _need(call, 5).decode(),
        "arguments": arguments,
        "content": content,
        "structured": _value(result[3]) if 3 in result else None,
    }


# --- one reading ---


def read(program: str, thread: str, timeout: float) -> list[Log]:
    """All files of one reading, the history first, or `Unread`.

    Nothing that the program prints reaches a message from here: its output is
    the private history, and of its report only fixed words and counts are used.
    """
    # What comes in while the pages are read may be missing, so the history is
    # that of the moment before.
    began = datetime.now(UTC)
    try:
        done = subprocess.run(
            [program, thread],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise Unread("too_slow") from None
    except OSError as error:
        raise Unread("reader_not_started", stops=True) from error
    try:
        report = json.loads(done.stderr.strip().rpartition(b"\n")[2])
        outcome, reason = report["outcome"], report.get("reason")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Unread("reader_failed", stops=True) from None
    if done.returncode or outcome != "read":
        if not isinstance(reason, str) or not _REASON.fullmatch(reason):
            reason = "reader_failed"
        raise Unread(reason, stops=report.get("scope") != "thread")

    first, _, rest = done.stdout.partition(b"\n")
    first += b"\n"
    try:
        history = typed(first)
        session, tools = records(rest, TOOLS) if rest else (thread, [])
    except ValueError:
        raise Unread("unreadable_history") from None
    if history.version != VERSION:
        raise Unread("other_version", stops=True)
    counts = history.turns, len(history.entries), len(tools)
    if (
        {history.session_id, session} != {thread}
        or counts != tuple(report.get(name) for name in ("turns", "items", "tools"))
        or not fits(tools, history)
    ):
        raise Unread("unreadable_history")
    left_out = [
        f"{report[name]} {text}"
        for name, text in (
            ("questions", "messages had structured questions, which are left out"),
            ("error_details", "turns had more details of an error, which are left out"),
            ("unlisted", "entries belong to turns that the provider did not list"),
        )
        if report.get(name)
    ]
    return logs(
        history,
        began,
        first,
        rest or None,
        tools,
        [
            "Every request named exactly this thread. The answers do not repeat it",
            *left_out,
        ],
        running=report.get("running") is True,
    )


def logs(
    history: History,
    moment: datetime,
    raw: bytes,
    raw_tools: bytes | None,
    tools: Sequence[dict[str, Any]],
    evidence: Sequence[str],
    *,
    running: bool,
) -> list[Log]:
    """The files of one reading with their descriptions, in the order to deliver."""
    base = history_log(history, moment, Content.of_bytes(raw), evidence, running)
    if raw_tools is None:
        return [base]
    found = [base, opaque_log(base, moment, Content.of_bytes(raw_tools), tools)]
    calls, refused = observed(tools)
    if calls or refused:
        record = {
            "schema": CALLS,
            "provider": "codex",
            "session_id": history.session_id,
            "version": history.version,
            "status": "inferred_fields",
            "items": calls,
            "refused": refused,
        }
        text = json.dumps(record, ensure_ascii=False, allow_nan=False)
        content = Content.of_bytes(text.encode() + b"\n")
        found.append(calls_log(base, moment, content, len(calls), refused))
    return found


def _client(version: str) -> dict[str, str]:
    return {"name": "codex-cloud-client", "version": version}


def _counted(names: Iterable[str]) -> str:
    return ", ".join(
        f"{name} {count}" for name, count in sorted(Counter(names).items())
    )


def history_log(
    history: History,
    moment: datetime,
    content: Content,
    evidence: Sequence[str],
    running: bool,
) -> Log:
    """A history and what it says of itself.

    Its completeness is not stated, because reasoning and some entries are only
    marked in it.
    """
    entries = history.entries
    said = [
        "All pages of turns and entries were read",
        f"{history.turns} turns, {len(entries)} entries: "
        + _counted(entry.kind for entry in entries),
        "Reasoning is marked and not exported",
    ]
    untyped = [entry.category for entry in entries if entry.kind == "unsupported"]
    if untyped:
        names = _counted(name or "unknown" for name in untyped)
        said.append(f"Entries that the library does not type: {names}")
    if "user_message_unparsed" in untyped:
        said.append(
            "The text of a user message with an input that the library does not type "
            "is missing"
        )
    said.append("Whether the provider shortened an output is not reported")
    return Log(
        "codex",
        history.session_id,
        moment,
        ".jsonl",
        content,
        {
            "client": _client(history.version),
            "method": METHOD,
            "evidence": ". ".join([*said, *evidence]) + ".",
            "running": True if running or history.running else None,
        },
    )


def opaque_log(
    base: Log,
    moment: datetime,
    content: Content,
    tools: Sequence[dict[str, Any]],
    more: str = "",
) -> Log:
    names = _counted(str(tool.get("category")) for tool in tools)
    said = (
        f"The provider's own records of tool calls in that history, undecoded: {names}."
    )
    return _tool_log(
        base, moment, content, "codex-cloud-opaque-tools", f"{said} {more}".strip()
    )


def calls_log(
    base: Log, moment: datetime, content: Content, calls: int, refused: int | None
) -> Log:
    rest = f", {refused} of another shape refused" if refused is not None else ""
    return _tool_log(
        base,
        moment,
        content,
        "codex-mcp-observed",
        "Read from the undecoded records of that history. The provider does not "
        f"document the fields, so their meaning is inferred. {calls} calls{rest}.",
    )


def _tool_log(
    base: Log, moment: datetime, content: Content, method: str, evidence: str
) -> Log:
    return Log(
        "codex",
        base.session_id,
        moment,
        ".jsonl",
        content,
        {
            "client": base.about["client"],
            "method": method,
            "evidence": evidence,
            "base_digest": f"sha256:{base.digest}",
        },
    )
