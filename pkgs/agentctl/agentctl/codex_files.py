"""Codex threads that were read before, from files of the operator's.

There are two kinds, each with a setting of its own:

- a folder of threads that Codex exported as Markdown, each file with a
  description beside it,
- a manifest that names one typed history per thread, and the file with its MCP
  calls if there is one. The undecoded tool records are in a folder of their own.

These files stay as they are. What agrees with its description is delivered byte
for byte. Anything else is a gap with a fixed reason, never a log.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .cloud_archive import Content, Log, Unread
from .cloud_receipts import CODEX_SESSION
from .cloud_submissions import moment
from .codex_history import (
    CALLS,
    TOOLS,
    History,
    calls_log,
    fits,
    history_log,
    opaque_log,
    records,
    typed,
)

# --- threads that Codex exported ---

METHOD = "codex-export"
_SECTION = re.compile(rb"^## (User|Assistant|Activity|Plan|Reasoning)[ \t]*\r?$", re.M)
_CLIENT = re.compile(r"(\S+) (\d+\.\d+\.\d+)\b.*")


def exports(folder: Path) -> Iterator[Path]:
    """The exports ``FOLDER/UUID/OBSERVED_UNIX_NS.md``, oldest first.

    The description is ``OBSERVED_UNIX_NS.meta.json``. If one of the two is
    missing, the export is named all the same. Other files are not data.
    """
    for thread in sorted(folder.iterdir()):
        if not CODEX_SESSION.fullmatch(thread.name) or not thread.is_dir():
            continue
        names = {
            path.name.partition(".")[0]
            for path in thread.iterdir()
            if path.name.endswith((".md", ".meta.json"))
        }
        for name in sorted(filter(str.isdecimal, names), key=int):
            yield thread / f"{name}.md"


def description(path: Path) -> Path:
    return path.with_suffix(".meta.json")


def export(path: Path) -> Log:
    """This export, if it is exactly what its description says."""
    thread, name = path.parent.name, path.stem
    try:
        about = json.loads(description(path).read_bytes())
    except FileNotFoundError:
        raise Unread("export_without_description") from None
    except (OSError, ValueError) as error:
        raise Unread("export_description_unreadable") from error
    if not isinstance(about, dict) or not path.is_file():
        raise Unread("export_unfinished")
    said = [about.get(key) for key in ("provider", "session_id", "filename")]
    if said != ["codex", thread, path.name] or about.get("observed_unix_ns") != int(
        name
    ):
        raise Unread("export_names_something_else")
    if about.get("bytes") != path.stat().st_size:
        raise Unread("export_unfinished")
    try:
        content = Content.of_file(path)
        observed = moment(int(name))
    except (OSError, OverflowError, ValueError) as error:
        raise Unread("export_unreadable") from error
    if _digest(about.get("sha256")) != content.digest:
        raise Unread("export_digest_differs")

    source, disconnected = str(about.get("source")), about.get("disconnected")
    client = _CLIENT.fullmatch(source)
    sections = {found.decode() for found in _SECTION.findall(content.bytes())}
    evidence = [
        f"{about.get('coverage')}",
        "A rendering of the thread by the client, without IDs, times and usage",
        "Tool calls are shown as activity"
        if "Activity" in sections
        else "Tool calls are missing: there is no activity section",
        "The state of the thread at that time and how its ID was checked are not "
        "recorded",
    ]
    return Log(
        "codex",
        thread,
        observed,
        ".md",
        content,
        {
            "client": client and {"name": client[1], "version": client[2]},
            "method": METHOD,
            "evidence": ". ".join(evidence) + ".",
            "disconnected": disconnected if isinstance(disconnected, bool) else None,
        },
    )


def _digest(text: object) -> str | None:
    return text.removeprefix("sha256:") if isinstance(text, str) else None


# --- typed histories that a manifest names ---


@dataclass(frozen=True)
class Named:
    """What the manifest says of one thread."""

    session_id: str
    history: Path
    digest: str
    size: int | None
    calls: Path | None
    calls_digest: str | None

    @property
    def files(self) -> tuple[Path, ...]:
        return self.history, *([self.calls] if self.calls else [])


def manifest(path: Path) -> list[Named]:
    """The rows of the manifest, or a `ValueError` that names the first bad one.

    It is a JSON list, an object with exactly one list of rows, or one row per
    line. Paths are absolute or relative to the manifest.
    """
    raw = path.read_bytes()
    try:
        value = json.loads(raw)
    except ValueError:
        value = [json.loads(line) for line in raw.splitlines() if line.strip()]
    if isinstance(value, dict):
        lists = [one for one in value.values() if isinstance(one, list)]
        value = lists[0] if len(lists) == 1 else None
    if not isinstance(value, list) or not raw.strip():
        raise ValueError("no list of threads")
    return [_named(path.parent, number, row) for number, row in enumerate(value, 1)]


def _named(root: Path, number: int, row: object) -> Named:
    try:
        thread, size = row["session_id"], row.get("size")
        digest, calls = _digest(row["sha256"]), row.get("mcp_path")
        if not CODEX_SESSION.fullmatch(thread) or not digest:
            raise ValueError
        return Named(
            thread,
            root / row["path"],
            digest,
            size if type(size) is int else None,
            root / calls if calls else None,
            _digest(row.get("mcp_sha256")),
        )
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise ValueError(f"row {number} names no thread, file and digest") from error


def tool_files(paths: Iterable[Path]) -> dict[str, list[Path]]:
    """Those of these files that hold undecoded tool records, by their thread."""
    found: dict[str, list[Path]] = {}
    for path in paths:
        try:
            thread, _ = records(path.read_bytes(), TOOLS)
        except (OSError, ValueError):
            continue  # an entry without its record is a gap of that thread
        found.setdefault(thread, []).append(path)
    return found


def histories(named: Named, tools: Mapping[str, list[Path]]) -> tuple[list[Log], list]:
    """The files of this thread in the order to deliver, and what is wrong.

    Only the history that the manifest names is taken. A tool file goes with it
    only if every record stands at its own entry of exactly this history.
    """
    try:
        content = Content.of_file(named.history)
        moment = datetime.fromtimestamp(named.history.stat().st_mtime, UTC)
        raw = content.bytes()
    except OSError as error:
        raise Unread("history_file_unreadable") from error
    if content.digest != named.digest or named.size not in (None, content.size):
        raise Unread("history_digest_differs")
    try:
        history = typed(raw)
    except ValueError as error:
        raise Unread("unreadable_history") from error
    if history.session_id != named.session_id:
        raise Unread("history_names_another_session")
    earlier = "Read earlier by a tool of the operator's. The time is that of the file"
    base = history_log(history, moment, content, [earlier], False)
    logs, gaps = [base], []
    for one in (
        _undecoded(base, history, tools.get(named.session_id, [])),
        _decoded(base, history, named) if named.calls else None,
    ):
        if isinstance(one, Log):
            logs.append(one)
        elif one:
            gaps.append(one)
    return logs, gaps


def _undecoded(base: Log, history: History, paths: list[Path]) -> Log | str | None:
    """The most complete fitting file with tool records, or why there is none."""
    best: tuple[int, Path, bytes, list[dict[str, Any]]] | None = None
    for path in paths:
        raw = path.read_bytes()
        _, tools = records(raw, TOOLS)
        if fits(tools, history) and (best is None or len(tools) > best[0]):
            best = len(tools), path, raw, tools
    if best:
        _, path, raw, tools = best
        at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        length, here = json.loads(raw).get("history_length"), len(history.entries)
        other = f"It was read with a history of {length} entries, not {here}."
        return opaque_log(
            base,
            at,
            Content.of_bytes(raw),
            tools,
            "" if length in (None, here) else other,
        )
    if paths:
        return "tool_records_do_not_fit"
    wanted = {entry.category for entry in history.entries}
    return "no_tool_records" if wanted & {"mcp", "dynamic_tool", "web_search"} else None


def _decoded(base: Log, history: History, named: Named) -> Log | str:
    try:
        content = Content.of_file(named.calls)
        raw = content.bytes()
        at = datetime.fromtimestamp(named.calls.stat().st_mtime, UTC)
        thread, calls = records(raw, CALLS)
    except (OSError, ValueError):
        return "tool_calls_unreadable"
    if content.digest != named.calls_digest:
        return "tool_calls_digest_differs"
    if thread != named.session_id or not fits(calls, history):
        return "tool_calls_do_not_fit"
    refused = json.loads(raw).get("refused")
    return calls_log(
        base, at, content, len(calls), refused if type(refused) is int else None
    )
