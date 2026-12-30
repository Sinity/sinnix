"""Put what is known of hosted sessions where another tool reads it.

Two private directories, both settings, are the whole interface to an importer
such as Polylogue:

- ``snapshots`` holds logs byte for byte as their source gave them. Each is a
  file of its own, ``PROVIDER/SESSION_ID/RETRIEVED_AT-DIGEST12.jsonl`` or
  ``.md``, and the same name with ``.json`` added describes it
  (`hosted-snapshot/1`). The log is written first and its description last, so a
  log without one is unfinished. A finished log is never changed or removed here.
  A shorter or compacted later one stands beside it.
- ``sessions`` holds the lines of `cloud_export`, one file per session and store,
  ``PROVIDER/SESSION_ID/STORE.jsonl``. There a newer line replaces the older one.

A file gets its name only once its bytes are complete and on disk. A temporary
name, if the file system needs one, ends in none of the suffixes above.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

from sinnix_lib.atomic import atomic_publish, atomic_publish_at
from sinnix_lib.files import open_regular

SCHEMA = "hosted-snapshot/1"
# What a description may say beside the required fields, in this order. A field
# that is not known is left out. ``base_digest`` belongs to a log that is only
# valid together with one other log of the same session.
OPTIONAL = (
    *("client", "method", "completeness", "evidence", "running"),
    *("disconnected", "turn_id", "base_digest"),
)
BLOCK = 1024 * 1024
NAME = re.compile(r"\d{8}T\d{6}Z-([0-9a-f]{12})\.(?:jsonl|md)")


class Damaged(OSError):
    """A file does not hold the bytes that its name or its reader promised."""


class Changed(Damaged):
    """A source is gone, or it is not what it was when it was described."""


class Unread(Exception):
    """There is no log of this session now, for a fixed and printable reason.

    ``stops`` means that every other session would meet the same obstacle, so the
    reader has to rest.
    """

    def __init__(self, reason: str, *, stops: bool = False) -> None:
        super().__init__(reason)
        self.reason, self.stops = reason, stops


class Unbound(Exception):
    """A log that does not name the session it was taken for, with the reason.

    Its session is not guessed. `set_aside` keeps the log.
    """

    def __init__(self, reason: str, log: Log) -> None:
        super().__init__(reason)
        self.reason, self.log = reason, log


class _Exactly(io.RawIOBase):
    """The first bytes of a file. Its end is an error if they were others."""

    def __init__(self, stream: BinaryIO, size: int, digest: str) -> None:
        self._stream, self._left, self._digest = stream, size, digest
        self._seen = hashlib.sha256()

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        wanted = self._left if size < 0 else min(size, self._left)
        try:
            data = self._stream.read(wanted) if wanted else b""
        except OSError as error:
            raise Changed("the source cannot be read any more") from error
        self._left -= len(data)
        self._seen.update(data)
        if not data and (self._left or self._seen.hexdigest() != self._digest):
            raise Changed("the source changed while it was copied")
        return data

    def close(self) -> None:
        self._stream.close()
        super().close()


@dataclass(frozen=True)
class Content:
    """Bytes that are known by their digest before they are copied."""

    size: int
    digest: str
    _open: Callable[[], BinaryIO] = field(repr=False)

    @classmethod
    def of_bytes(cls, data: bytes) -> Content:
        return cls(
            len(data), hashlib.sha256(data).hexdigest(), lambda: io.BytesIO(data)
        )

    @classmethod
    def of_file(cls, path: Path, size: int | None = None) -> Content:
        """The file, or the beginning of one that still grows."""
        seen, count = hashlib.sha256(), 0
        with open_regular(path) as stream:
            left = os.fstat(stream.fileno()).st_size if size is None else size
            while left and (data := stream.read(min(BLOCK, left))):
                seen.update(data)
                count, left = count + len(data), left - len(data)
        if left:
            raise Changed(f"{path} is shorter than it was")
        return cls(count, seen.hexdigest(), lambda: path.open("rb"))

    def open(self) -> _Exactly:
        try:
            return _Exactly(self._open(), self.size, self.digest)
        except OSError as error:
            raise Changed("the source is gone") from error

    def bytes(self) -> bytes:
        with self.open() as stream:
            return b"".join(iter(lambda: stream.read(BLOCK), b""))


@dataclass(frozen=True)
class Log:
    """One retrieved log and what is known about it."""

    provider: str
    session_id: str
    retrieved_at: datetime
    suffix: str  # .jsonl or .md
    content: Content
    about: dict[str, Any]

    @property
    def digest(self) -> str:
        return self.content.digest

    @property
    def name(self) -> str:
        moment = self.retrieved_at.astimezone(UTC)
        return f"{moment:%Y%m%dT%H%M%SZ}-{self.digest[:12]}{self.suffix}"

    def description(self) -> dict[str, Any]:
        moment = self.retrieved_at.astimezone(UTC)
        return {
            "schema": SCHEMA,
            "provider": self.provider,
            "session_id": self.session_id,
            "retrieved_at": f"{moment:%Y-%m-%dT%H:%M:%SZ}",
            "digest": f"sha256:{self.digest}",
            **{
                name: self.about[name]
                for name in OPTIONAL
                if self.about.get(name) is not None
            },
        }


def json_files(folder: Path) -> list[Path]:
    """The JSON files below a folder of sources, which has to be there."""
    os.scandir(folder).close()
    return [
        path
        for path in sorted(folder.rglob("*.json*"))
        if path.suffix in (".json", ".jsonl") and path.is_file()
    ]


def private(folder: Path) -> Path:
    """Make the folder, and each missing one above it, for its owner only."""
    if not folder.is_dir():
        private(folder.parent)
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            _sync(folder.parent)
    return folder


def closed(root: Path) -> Path:
    """The root of a delivery. Nobody but its owner may look into it."""
    private(root)
    if root.stat().st_mode & 0o077:
        root.chmod(0o700)
    return root


def _sync(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def finished(root: Path, provider: str, session_id: str) -> dict[str, dict[str, Any]]:
    """The descriptions of a session's finished logs by file name, oldest first."""
    folder = root / provider / session_id
    try:
        names = {entry.name for entry in os.scandir(folder)}
    except FileNotFoundError:
        return {}
    found = {}
    for name in sorted(names):
        if NAME.fullmatch(name) and name + ".json" in names:
            try:
                about = json.loads((folder / f"{name}.json").read_bytes())
                if about["schema"] != SCHEMA or not isinstance(about["digest"], str):
                    raise ValueError("another kind of description")
            except (ValueError, KeyError, TypeError) as error:
                raise Damaged(f"{folder / name}.json is no description") from error
            found[name] = about
    return found


def deliver(root: Path, logs: Iterable[Log]) -> list[str]:
    """Write each log that is not there yet, in order; return the names of those.

    The same bytes are not written twice, whenever they were retrieved. Only a
    log that belongs to another one has to be there again for a new one of that.
    """
    there: dict[tuple[str, str], dict[str, tuple[str, str | None]]] = {}
    written = []
    for log in logs:
        session = log.provider, log.session_id
        if session not in there:
            there[session] = {
                name: (about["digest"], about.get("base_digest"))
                for name, about in finished(root, *session).items()
            }
        names = there[session]
        same = f"sha256:{log.digest}", log.about.get("base_digest")
        if same in names.values():
            continue
        while log.name in names:  # the same second and bytes for another base
            later = log.retrieved_at + timedelta(seconds=1)
            log = replace(log, retrieved_at=later)
        folder = private(closed(root) / log.provider / log.session_id)
        _write(folder, log, log.description())
        names[log.name] = same
        written.append(log.name)
    return written


def set_aside(root: Path, log: Log, reason: str) -> bool:
    """Keep a log that names no known session, in a folder that nobody imports.

    Its description has the reason in the place of the session.
    """
    folder = private(closed(root) / log.provider)
    if any(log.digest[:12] in name for name in os.listdir(folder)):
        return False
    about = log.description() | {"problem": reason}
    del about["session_id"]
    _write(folder, log, about)
    return True


def _write(folder: Path, log: Log, about: dict[str, Any]) -> None:
    """The log, then its description.

    The same content with the same time has the same name, so a second call
    completes what an interrupted one left.
    """
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        if not (folder / log.name).exists():
            with log.content.open() as stream:
                atomic_publish_at(
                    descriptor, log.name, stream, fsync=True, exclusive=True
                )
        elif Content.of_file(folder / log.name).digest != log.digest:
            raise Damaged(f"{folder / log.name} does not hold what its name says")
        text = json.dumps(about, ensure_ascii=False, allow_nan=False)
        atomic_publish_at(
            descriptor,
            log.name + ".json",
            text.encode() + b"\n",
            fsync=True,
            exclusive=True,
        )
    finally:
        os.close(descriptor)


def deliver_lines(root: Path, lines: Iterable[str]) -> int:
    """Write each line that differs from the one there; return how many did."""
    closed(root)
    written = 0
    for line in lines:
        one = json.loads(line)
        folder = root / one["provider"] / one["session_id"]
        path, data = folder / f"{one['store']}.jsonl", line.encode() + b"\n"
        try:
            if path.read_bytes() == data:
                continue
        except FileNotFoundError:
            private(folder)
        atomic_publish(path, data, fsync=True)
        written += 1
    return written
