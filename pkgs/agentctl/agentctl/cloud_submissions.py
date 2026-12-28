"""The exact text of each task and message that a provider confirmed.

A provider's own log can lack a message: a stream of Codex events never holds
it, and a copy of a Claude session can leave it out without a word. So every
confirmed one is a private file here, `agentctl-confirmed-submission/1`, one JSON
object on one line. Confirmed means that the provider started the session or
queued the message. Whether the session ever read it is another question.

``<state_dir>/cloud/submissions`` is the only place where AgentCTL keeps such a
text, apart from the input of the job that sent it. A receipt has only a digest
of its request. That digest also proves which text belonged to an older receipt,
from before these files.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sinnix_lib.atomic import atomic_publish

from . import cloud_receipts, job_queries, retention
from .cloud_archive import Content, Log, private
from .config import Config
from .limits import MAX_LAUNCH_INPUT_BYTES
from .operator_view import parse_stamp

SCHEMA = "agentctl-confirmed-submission/1"
METHOD = "agentctl-submissions"
# What a receipt's kind is called in these files. The third name there is
# `external_launch`, for a session that something else started and recorded.
KINDS = {"submission": "launch", "follow_up": "followup"}

# A session nobody watches should end with a report and not with a question.
UNATTENDED = (
    "Do not wait for an approval or ask for access to anything else, because "
    "nobody may be there to answer. Say in the result what was out of reach."
)


def task(
    repository: str, brief: str | None, branch: str | None, *, alone: bool = True
) -> str:
    """The text that starts a session. The first launches had no last sentence."""
    text = f"{_opening(repository)}{brief or ''}"
    if branch:
        text += f"\nPush the result to {repository} on branch {branch}."
    return f"{text}\n{UNATTENDED}" if alone else text


def _opening(repository: str) -> str:
    return f"Repository {repository}. Read its project instructions.\n"


def message(text: str) -> str:
    # An option in the message must stay text for the client.
    return "\n" + text if text.startswith("-") else text


@dataclass(frozen=True)
class Submission:
    provider: str
    session_id: str
    job_id: str | None
    kind: str
    queued: datetime
    text: str
    turn_id: str | None
    raw: bytes

    def log(self) -> Log:
        """The file as it is, for `cloud_archive`."""
        what = "queued this message" if self.kind == "followup" else "started this task"
        return Log(
            self.provider,
            self.session_id,
            self.queued,
            ".jsonl",
            Content.of_bytes(self.raw),
            {
                "method": METHOD,
                "evidence": f"The provider confirmed that it {what}. This is no "
                "evidence that the session has read it.",
            },
        )


def moment(value: object) -> datetime:
    """A time as text, or as a Unix time in seconds or any finer unit."""
    if isinstance(value, str) and (parsed := parse_stamp(value)):
        return parsed.astimezone(UTC)
    if type(value) in (int, float) and value > 0:
        while value > 1e11:
            value /= 1000
        return datetime.fromtimestamp(value, UTC)
    raise ValueError("no time")


def read(raw: bytes) -> Submission | None:
    """The submission in these bytes, or None if this is another kind of file.

    A damaged one is a `ValueError`. More fields than these are left alone.
    """
    try:
        one = json.loads(raw)
        if not isinstance(one, dict) or one.get("schema") != SCHEMA:
            return None
        provider, session, text = one["provider"], one["session_id"], one["text"]
        digest = hashlib.sha256(text.encode()).hexdigest()
        if (
            cloud_receipts.session_name(provider, session) != session
            or one["kind"] not in (*KINDS.values(), "external_launch")
            or one["sha256"].removeprefix("sha256:") != digest
        ):
            raise ValueError("a field has another value than it should")
        return Submission(
            provider,
            session,
            one["job_id"],
            one["kind"],
            moment(one["queued"]),
            text,
            one.get("turn_id"),
            raw,
        )
    except (KeyError, TypeError, AttributeError, RecursionError) as error:
        raise ValueError("not a confirmed submission") from error
    except cloud_receipts.AgentError as error:
        raise ValueError("a submission to no known kind of session") from error


# --- AgentCTL's own files ---


def folder(config: Config) -> Path:
    return config.state_dir / "cloud" / "submissions"


def _path(config: Config, receipt: str) -> Path:
    return folder(config) / f"{receipt}.jsonl"


def keep(config: Config, record: Mapping[str, Any], text: str) -> None:
    """Write the file of this confirmed record once. The receipt is saved."""
    path = _path(config, record["id"])
    if not path.exists():
        _write(path, _file(config, record, text))


def _write(path: Path, raw: bytes) -> None:
    private(path.parent)
    atomic_publish(path, raw, fsync=True, exclusive=True)


def _file(config: Config, record: Mapping[str, Any], text: str) -> bytes:
    stored = cloud_receipts.directory(config) / f"{record['id']}.json"
    queued = moment(record["submitted_at"]).isoformat(timespec="milliseconds")
    one = {
        "schema": SCHEMA,
        "provider": record["provider"],
        "session_id": record["session_id"],
        "job_id": record["job_id"],
        "kind": KINDS[record["kind"]],
        "queued": queued.replace("+00:00", "Z"),
        "text": text,
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
        "receipt_sha256": hashlib.sha256(stored.read_bytes()).hexdigest(),
        "turn_id": record["id"],
    }
    return json.dumps(one, ensure_ascii=False).encode() + b"\n"


def withdraw(config: Config, receipt: str) -> None:
    """The client contradicted itself, so nothing is confirmed after all."""
    _path(config, receipt).unlink(missing_ok=True)


def own(config: Config, receipt: str) -> Submission | None:
    """The submission of this receipt, if its text is kept."""
    path = _path(config, receipt)
    try:
        return read(path.read_bytes())
    except FileNotFoundError:
        return None
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error


# --- receipts from before these files ---


def catch_up(
    config: Config, record: Mapping[str, Any], *, write: bool = True
) -> Submission | None:
    """The submission of this confirmed receipt, sought if it was not kept.

    Its text is one of the arguments of the job that sent it, and only the one
    that gives the digest in the receipt.
    """
    if known := own(config, record["id"]):
        return known
    for argument in _arguments(config, record.get("job_id")):
        for text in (argument, argument.partition("=")[2]):
            if exact := _sent(record, text):
                raw = _file(config, record, exact)
                if write:
                    _write(_path(config, record["id"]), raw)
                return read(raw)
    return None


def _arguments(config: Config, job: str | None) -> list[str]:
    """The command line in the job's private input, also after its retention."""
    if not job or not retention.JOB_ID.fullmatch(job):
        return []
    name = f"{job}.json"
    raw = job_queries.read_bounded(config.inputs_dir / name, MAX_LAUNCH_INPUT_BYTES)
    if raw is None and (entry := retention.archived(config, job)):
        raw = retention.read_member(config, entry, f"inputs/{name}")
    try:
        words = json.loads(raw)["argv"] if raw else []
    except (ValueError, KeyError, TypeError):
        return []
    return [word for word in words if isinstance(word, str)]


def _sent(record: Mapping[str, Any], text: str) -> str | None:
    """The whole text of this record, if its request was for this one."""
    provider, wanted = record["provider"], record["request"]
    if record["kind"] == "follow_up":
        request = "message", provider, record["session_id"], text
        return message(text) if cloud_receipts.digest(*request) == wanted else None
    # A branch that was named later is no part of the request.
    asked = record.get("result_source", "request") == "request"
    branch = record["result_branch"] if asked else None
    allowed = record.get("allowed") or {}
    names = ("environment", "model", "effort")
    request = (
        *(provider, record["repository"], *(record[name] for name in names)),
        *(branch, text),
    )
    consent = {name: bool(allowed.get(name)) for name in ("settings", "repository")}
    # The first launches did not ask for consent, and nothing told their digest.
    if wanted not in (
        cloud_receipts.digest(*request, consent),
        cloud_receipts.digest(*request),
    ):
        return None
    # Receipts have the client's version since the text has its last sentence.
    alone = "client_version" in record
    return task(record["repository"], text, branch, alone=alone)


def among(record: Mapping[str, Any], messages: Sequence[str]) -> bool:
    """Whether the whole user messages of a session hold the text of this record.

    The first one is the task that started the session, if it opens like one of
    AgentCTL's. A later message is known by the digest in its receipt.
    """
    if record["kind"] != "follow_up":
        opening = _opening(record["repository"])
        return bool(messages) and messages[0].startswith(opening)
    return any(
        _sent(record, text)
        for one in messages
        for text in (one, one.removeprefix("\n"), f"{one}\n")
    )


# --- files that something else wrote ---


def found(paths: Iterable[Path]) -> Iterator[tuple[Path, Submission | None]]:
    """The submissions among these files. None stands for one that cannot be used.

    Files of another kind are passed over.
    """
    for path in paths:
        try:
            if one := read(path.read_bytes()):
                yield path, one
        except (OSError, ValueError):
            yield path, None


def remaining(
    config: Config,
    records: Iterable[Mapping[str, Any]],
    others: Iterable[Submission],
    *,
    lost: Collection[str] = (),
    write: bool = True,
) -> tuple[list[Submission], list[Mapping[str, Any]]]:
    """What AgentCTL adds to the submissions that something else collected.

    These are its own files for the confirmed receipts that none of the others
    stands for, and the receipts whose text nobody has. One file stands for one
    receipt, because the same text can be sent twice. The text of a ``lost``
    receipt was sought before.
    """
    left = list(others)

    def taken(record: Mapping[str, Any], **facts: Any) -> bool:
        """Whether one of the files that are left is that of this record."""
        follows = record["kind"] == "follow_up"
        facts |= {name: record[name] for name in ("provider", "session_id")}
        for one in left:
            if (one.kind == "followup") == follows and all(
                _agrees(getattr(one, name), value) for name, value in facts.items()
            ):
                left.remove(one)
                return True
        return False

    found, without = [], []
    rest = [
        one for one in records if not taken(one, queued=moment(one["submitted_at"]))
    ]
    for record in rest:
        known = None
        if record["id"] not in lost:
            known = catch_up(config, record, write=write)
        if known:
            if not taken(record, text=known.text):
                found.append(known)
        # Without a text of its own only the job, and then the kind, can tell.
        elif not (
            taken(record, job_id=record.get("job_id") or "none") or taken(record)
        ):
            without.append(record)
    return found, without


def _agrees(one: Any, other: Any) -> bool:
    if isinstance(one, datetime):
        return abs((one - other).total_seconds()) <= 1
    return one == other


# --- the comparison with a copy ---


def plain(text: str) -> str:
    """The text without a difference in its white space."""
    return " ".join(text.split())


def matches(
    submissions: Sequence[Submission], messages: Iterable[str]
) -> list[str | None]:
    """How each submission is found among a session's user messages, if it is.

    ``equal`` is a message of its own, ``contained`` stands inside a longer one.
    No part of a message answers for two submissions, so the same text sent twice
    has to be there twice. If it is there once, that is the newer one: a copy
    loses what is old.
    """
    left = [plain(one) for one in messages]
    texts = [plain(one.text) for one in submissions]
    how: list[str | None] = [None] * len(texts)
    order = sorted(
        range(len(texts)), key=lambda index: submissions[index].queued, reverse=True
    )
    for index in order:
        for place in reversed(range(len(left))):
            if texts[index] and left[place] == texts[index]:
                left[place], how[index] = "", "equal"
                break
    # The longest first, or a short one could take a piece out of it.
    order.sort(key=lambda index: len(texts[index]), reverse=True)
    for index in order:
        if how[index] or not texts[index]:
            continue
        pattern = re.compile(rf"(?<!\w){re.escape(texts[index])}(?!\w)")
        for place in reversed(range(len(left))):
            if match := pattern.search(left[place]):
                before, after = left[place][: match.start()], left[place][match.end() :]
                left[place], how[index] = f"{before}\0{after}", "contained"
                break
    return how
