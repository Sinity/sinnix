"""The made-up delivery in docs/examples, which an importer can test itself with.

Its logs are written by hand. The test lays each one where a capture finds logs of
its kind and lets two captures deliver them. The result is the example again, byte
for byte: names, descriptions, decoded calls and lines. So this code writes what the
example shows and accepts what it holds.

`imported` knows only the rules in docs/hosted-session-exchange.md.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import test_cloud
import test_cloud_capture
from agentctl import (
    claude_copies,
    cloud_capture,
    cloud_client,
    cloud_receipts,
    cloud_submissions,
    codex_history,
    codex_streams,
)
from test_cloud_capture import Host, capture, log_of

checkout, host = test_cloud.checkout, test_cloud_capture.host

EXAMPLE = Path(os.environ["SINNIX_HOSTED_EXAMPLES"]) / "hosted-delivery"
CODEX, COLLECTED = (f"019b8d99-6900-7000-8000-0000000000{end}" for end in (21, 22))
CLAUDE, SILENT = "session_example0021", "session_example0022"
STORE = f"{0x21:032x}"

About = dict[str, Any]


def at(text: str) -> datetime:
    return datetime.fromisoformat(f"2026-01-05T{text}+00:00")


# The first capture comes while the second turn of the Codex thread is at work.
RUNS = at("10:30:00"), at("15:00:00")


def logs() -> Iterator[tuple[Path, About]]:
    for path in sorted((EXAMPLE / "snapshots").rglob("*.json")):
        yield path.with_suffix(""), json.loads(path.read_bytes())


# --- the machine on which these logs were made ---


def receipt(
    number: int, provider: str, session: str, created: str, **more: Any
) -> dict[str, Any]:
    known = {
        "project": "example-app",
        "repository": "example-org/example-app",
        "session_id": session,
        "created_at": at(created).isoformat(),
    }
    kind = more.pop("kind", "follow_up")
    record = cloud_receipts.blank(
        kind, f"cloud-{number:032x}", provider, **known, **more
    )
    changed = record["client"]["ended_at"] or record["created_at"]
    return record | {"revision": 1 if kind == "adopted" else 4, "updated_at": changed}


def sent(number: int, session: str, created: str, accepted: str, **more: Any):
    """A message that a client of AgentCTL sent, and what it heard afterwards."""
    codex = session == CODEX
    events = codex and next(
        log for log, about in logs() if about.get("turn_id") == f"cloud-{number:032x}"
    )
    turn = {"state": "unobserved", "started_at": None, "observed_at": None}
    ended, reports = more.pop("ended", accepted), ()
    if events:
        heard = codex_streams.read(events.read_bytes().splitlines())
        state = {"unobserved": "disconnected", "running": "disconnected"}
        turn = {
            "state": state.get(heard.state, heard.state),
            "started_at": at(more.pop("started")).isoformat(),
            "observed_at": at(ended).isoformat(),
        }
        reports = heard.reports
    usage, gap = cloud_client.usage(reports, "0.180.0")
    return receipt(
        number,
        "codex" if codex else "claude",
        session,
        created,
        client_version="0.180.0" if codex else "2.1.355",
        model="example-large",
        effort="high",
        launched_by={"harness": "claude", "session_id": "example-local-session"},
        base={"branch": "main", "commit": "1" * 40},
        submission="submitted",
        submitted_at=at(accepted).isoformat(),
        turn=turn,
        client={
            "outcome": "exited",
            "exit_code": 0,
            "ended_at": at(ended).isoformat(),
            "heard_at": at(ended).isoformat(),
        },
        usage=usage,
        usage_gap=gap,
        **more,
    )


def receipts() -> list[dict[str, Any]]:
    task = {"kind": "submission"}
    return [
        sent(
            *(0x201, CODEX, "09:59:58", "10:00:01"),
            **{"started": "10:00:02", "ended": "10:05:01", "job_id": "example-cloud-1"},
            **{"result_branch": "agent/report-json", "result_source": "request"},
            **task,
        ),
        sent(
            *(0x202, CODEX, "10:20:00", "10:20:03"),
            **{"started": "10:20:04", "ended": "10:24:00", "job_id": "example-cloud-2"},
        ),
        sent(
            *(0x203, CODEX, "10:45:00", "10:45:02"),
            **{"started": "10:45:03", "ended": "10:50:01", "job_id": "example-cloud-3"},
        ),
        receipt(0x204, "codex", COLLECTED, "11:30:00", kind="adopted"),
        sent(0x205, CLAUDE, "10:10:00", "10:10:04", **task),
        sent(0x206, CLAUDE, "10:25:00", "10:25:02"),
        sent(0x207, CLAUDE, "12:10:00", "12:10:02"),
        sent(0x208, CLAUDE, "12:20:00", "12:20:02"),
        receipt(0x209, "claude", SILENT, "13:05:00", kind="adopted"),
    ]


class Machine:
    """Where a capture finds the logs of the example."""

    def __init__(self, host: Host, config) -> None:
        self.host, self.config, self.root = host, config, host.root / "made"
        self.manifest: list[dict[str, Any]] = []
        self.clones = self.root / "clones"
        for folder in ("submissions", "exports", "histories"):
            (self.root / folder).mkdir(parents=True)
        host.uses(
            claude_projects=self.root / "claude" / "projects",
            claude_clones=[str(self.clones)],
            submissions=self.root / "submissions",
            codex_exports=self.root / "exports",
            codex_manifest=self.root / "manifest.json",
        )
        # The store has a random name, which stays as long as it goes on.
        store = cloud_receipts.directory(config) / "store.json"
        store.write_text(json.dumps({"store": STORE, "receipts": {}}))
        changed = str(store.stat().st_ctime_ns)
        store.with_name("store.anchor").write_text(changed)

    def write(self, path: Path, raw: bytes, about: About | None = None) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        if about:
            moment = datetime.fromisoformat(about["retrieved_at"]).timestamp()
            os.utime(path, (moment, moment))
        return path

    def receipt(self, record: dict[str, Any]) -> None:
        path = cloud_receipts.directory(self.config) / f"{record['id']}.json"
        self.write(path, json.dumps(record).encode())

    def log(self, log: Path, about: About) -> None:
        raw, session = log.read_bytes(), about["session_id"]
        match about["method"]:
            case "agentctl-submissions":
                turn = json.loads(raw).get("turn_id")
                folder = (
                    cloud_submissions.folder(self.config)
                    if turn
                    else self.root / "submissions"
                )
                self.write(folder / f"{turn or 'external'}.jsonl", raw)
            case codex_streams.METHOD:
                self.write(codex_streams.path(self.config, about["turn_id"]), raw)
            case codex_streams.FROM_OUTPUT:
                # The launcher's own notes stand between the events there.
                head, _, rest = raw.partition(b"\n")
                notes = b"\n".join((b"a note of the launcher", head, b"another", rest))
                attempt = "example-cloud-1.attempts/1/output.log"
                self.write(self.config.jobs_dir / attempt, notes)
            case "codex-export":
                moment = datetime.fromisoformat(about["retrieved_at"])
                name = int(moment.timestamp()) * 10**9
                path = self.root / "exports" / session / f"{name}.md"
                self.write(path, raw)
                said = {
                    "provider": "codex",
                    "session_id": session,
                    "source": "codex-cli 0.180.0 /export",
                    "observed_unix_ns": name,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "disconnected": about["disconnected"],
                    "coverage": "rendered, completeness unknown",
                    "filename": path.name,
                    "bytes": len(raw),
                }
                self.write(path.with_suffix(".meta.json"), json.dumps(said).encode())
            case codex_history.METHOD if session == COLLECTED:
                path = self.root / "histories" / f"{session}.json"
                digest = hashlib.sha256(raw).hexdigest()
                row = {"session_id": session, "path": str(path), "sha256": digest}
                self.manifest.append(row)
                self.write(path, raw, about)
            case "codex-mcp-observed" if session == COLLECTED:
                path = self.root / "histories" / f"{session}-calls.json"
                digest = hashlib.sha256(raw).hexdigest()
                self.manifest[-1] |= {"mcp_path": str(path), "mcp_sha256": digest}
                self.write(path, raw, about)
            case codex_history.METHOD:
                self.answer(raw, about)
            case claude_copies.METHOD:
                local = json.loads(raw.splitlines()[-1])["sessionId"]
                folder = claude_copies.project(self.clones / local)
                projects = self.root / "claude" / "projects"
                self.write(projects / folder / f"{local}.jsonl", raw, about)
            case method:  # comes out of the history it was read with
                assert method in ("codex-cloud-opaque-tools", "codex-mcp-observed")
        self.write(self.root / "manifest.json", json.dumps(self.manifest).encode())

    def answer(self, raw: bytes, about: About) -> None:
        """What the reader gives for this thread, with the tools of this reading."""
        tools = [
            log.read_bytes()
            for log, one in logs()
            if one["method"] == "codex-cloud-opaque-tools"
            and one["base_digest"] == about["digest"]
        ]
        report = {
            "outcome": "read",
            "turns": len(json.loads(raw)["turns"]),
            "items": len(json.loads(raw)["items"]),
            "tools": sum(len(json.loads(one)["items"]) for one in tools),
            "running": about.get("running", False),
        }
        out = b"".join((raw, *tools)).decode()
        self.host.answers(about["session_id"], out, report, 0)


def files(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_two_captures_write_exactly_the_example(
    host, config, capsys, monkeypatch
) -> None:
    machine, since = Machine(host, config), at("00:00:00")
    for moment in RUNS:

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None, moment=moment):
                return moment

        for record in receipts():
            if since < datetime.fromisoformat(record["created_at"]) <= moment:
                machine.receipt(record)
        for log, about in logs():
            if since < datetime.fromisoformat(about["retrieved_at"]) <= moment:
                machine.log(log, about)
        monkeypatch.setattr(cloud_capture, "clock", lambda moment=moment: moment)
        monkeypatch.setattr(codex_history, "datetime", Clock)
        code, done = capture(capsys, "--all")
        assert (code, done["problems"]) == (0, [])
        since = moment

    made = host.root / "shared"
    assert files(made) == files(EXAMPLE), (
        f"If the format is meant to change, replace {EXAMPLE} with {made} and tell "
        "the importer's side."
    )
    standing = {
        session: (log_of(done, session)["state"], log_of(done, session)["reasons"])
        for session in (CODEX, COLLECTED, CLAUDE, SILENT)
    }
    assert standing == {
        CODEX: ("captured", []),
        COLLECTED: ("captured", []),
        CLAUDE: ("partial", ["copied", "messages_missing"]),
        SILENT: ("missing", ["reader_off"]),
    }
    code, again = capture(capsys, "--all")
    assert (code, again["new"], again["lines"]) == (0, {}, 0)


def test_agentctl_writes_its_confirmed_messages_like_these(config) -> None:
    records = {record["id"]: record for record in receipts()}
    kinds = Counter()
    for log, about in logs():
        if about["method"] != cloud_submissions.METHOD:
            continue
        raw = log.read_bytes()
        one = json.loads(raw)
        kinds[about["provider"], one["kind"]] += 1
        if "turn_id" not in one:
            assert not raw.endswith(b"\n")  # from another tool
            continue
        record = records[one["turn_id"]]
        path = cloud_receipts.directory(config) / f"{record['id']}.json"
        path.write_text(json.dumps(record))
        cloud_submissions.keep(config, record, one["text"])
        path = cloud_submissions.folder(config) / f"{record['id']}.jsonl"
        # The digest names one state of a receipt, which is not in the example.
        digest = json.loads(path.read_bytes())["receipt_sha256"]
        made = path.read_bytes().replace(
            digest.encode(), one["receipt_sha256"].encode()
        )
        assert made == raw
    assert kinds == {
        ("codex", "launch"): 1,
        ("codex", "followup"): 2,
        ("codex", "external_launch"): 1,
        ("claude", "launch"): 1,
        ("claude", "followup"): 3,
    }


# --- what an importer makes of it ---


def squeezed(text: str) -> str:
    return re.sub(r"\s+", "", text)


def spoken(content: str | list[dict[str, Any]]) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(part["text"] for part in content if "text" in part)


class Imported:
    """One session as a reader of the documented rules has it."""

    def __init__(self) -> None:
        self.lines: list[dict[str, Any]] = []
        self.sent: list[str] = []
        self.said: dict[str, str] = {}  # user messages by the provider's ID
        self.queued: dict[str, str] = {}
        self.untyped: Counter[str] = Counter()  # in the newest history
        self.decoded = 0
        self.turns: set[str] = set()
        self.tokens: dict[str, dict[str, int]] = {}  # by turn or answer
        self.entries: dict[str, dict[str, Any]] = {}
        self.rendered = 0

    def messages(self) -> list[str]:
        """Each message once, whatever number of logs has it."""
        found = list(self.said.values())
        for text in (*self.queued.values(), *self.sent):
            if not any(squeezed(text) in squeezed(one) for one in found):
                found.append(text)
        return found


def described(root: Path) -> Iterator[tuple[About, bytes]]:
    """Every finished log with its description, oldest first."""
    found = []
    for path in root.rglob("*.json"):
        about, raw = json.loads(path.read_bytes()), path.with_suffix("").read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        moment = datetime.fromisoformat(about["retrieved_at"]).astimezone(UTC)
        name = f"{moment:%Y%m%dT%H%M%SZ}-{digest[:12]}"
        assert about["schema"] == "hosted-snapshot/1"
        assert about["digest"] == f"sha256:{digest}"
        assert path.relative_to(root).parts[:2] == (
            *(about["provider"], about["session_id"]),
        )
        assert path.name in (f"{name}.jsonl.json", f"{name}.md.json")
        found.append((about["retrieved_at"], path.name, about, raw))
    for _, _, about, raw in sorted(found, key=lambda one: one[:2]):
        yield about, raw


def imported(root: Path) -> dict[str, Imported]:
    sessions: dict[str, Imported] = {}
    for path in (root / "sessions").rglob("*.jsonl"):
        for text in path.read_text().splitlines():
            line = json.loads(text)
            assert path.relative_to(root / "sessions").parts == (
                *(line["provider"], line["session_id"], f"{line['store']}.jsonl"),
            )
            session = sessions.setdefault(line["session_id"], Imported())
            session.lines.append(line)
            for turn in line["turns"]:
                if turn["usage"]:
                    session.tokens[turn["id"]] = turn["usage"]["counters"]
    found = list(described(root / "snapshots"))
    # The files of one reading have one time, so their names do not order them.
    logs = {about["digest"]: raw for about, raw in found}
    for about, raw in found:
        session = sessions[about["session_id"]]
        first = raw.partition(b"\n")[0]
        one = json.loads(first) if first.startswith(b"{") else {}
        match one.get("schema"):
            case "agentctl-confirmed-submission/1":
                assert hashlib.sha256(one["text"].encode()).hexdigest() == one["sha256"]
                session.sent.append(one["text"])
            case "codex-typed-history/1":
                history(session, one)
            case "codex-cloud-opaque-tools/1" | "codex-mcp-observed/1":
                items = json.loads(logs[about["base_digest"]])["items"]
                for tool in one["items"]:
                    entry = items[tool["ordinal"]]
                    assert entry["item"] == {"type": "unsupported"}
                    same = "turn_id", "started_at_ms", "completed_at_ms"
                    assert [tool[name] for name in same] == [
                        entry[name] for name in same
                    ]
                    if "provider_tool_base64" in tool:
                        size = len(base64.b64decode(tool["provider_tool_base64"]))
                        assert size == tool["bytes"]
                    else:
                        session.decoded += 1
            case None if about["provider"] == "claude":
                copy(session, raw)
            case None if about["method"] == "codex-export":
                session.rendered += 1
            case None:
                events(session, about, raw)
            case other:
                raise AssertionError(f"an unknown kind of log: {other}")
    return sessions


def history(session: Imported, one: dict[str, Any]) -> None:
    """Entries with an ID replace their earlier state. The others have none."""
    session.turns |= {turn["id"] for turn in one["turns"]}
    session.untyped.clear()
    for entry in one["items"]:
        item = entry["item"]
        if "id" in item:
            session.entries[item["id"]] = item
            if item["type"] == "user":
                session.said[item["id"]] = spoken(item["content"])
        else:
            session.untyped[entry.get("unsupported_category") or "unknown"] += 1


def events(session: Imported, about: About, raw: bytes) -> None:
    """The events of one turn. Its line has the same counters."""
    (line,) = session.lines
    (turn,) = [one for one in line["turns"] if one["id"] == about["turn_id"]]
    rows = [json.loads(text) for text in raw.splitlines()]
    ends = [row for row in rows if row["type"] == "turn.completed"]
    assert bool(ends) == (about["completeness"]["end"] == "complete")
    if ends and any(ends[0]["usage"].values()):
        assert session.tokens[turn["id"]] == ends[0]["usage"]
    elif ends:
        assert turn["gaps"]["usage"] == "zero_placeholder"


def copy(session: Imported, raw: bytes) -> None:
    for text in raw.splitlines():
        record = json.loads(text)
        if not record.get("remoteSourced"):
            continue
        message, name = record.get("message", {}), record["uuid"]
        attachment = record.get("attachment", {})
        if record["type"] == "assistant":
            session.tokens[message["id"]] = message["usage"]
            for block in message["content"]:
                if block["type"] == "tool_use":
                    session.entries[block["id"]] = block
        elif record["type"] == "user" and not record.get("isCompactSummary"):
            if said := spoken(message["content"]):
                session.said[name] = said
        elif attachment.get("commandMode") == "prompt":
            session.queued[name] = attachment["prompt"]


def test_an_importer_gets_what_the_document_says() -> None:
    sessions = imported(EXAMPLE)
    assert {
        session: (len(one.lines[0]["turns"]), len(one.turns), len(one.messages()))
        for session, one in sessions.items()
    } == {
        CODEX: (3, 4, 4),
        COLLECTED: (0, 1, 1),
        CLAUDE: (4, 0, 4),
        SILENT: (0, 0, 0),
    }
    thread = sessions[CODEX]
    kinds = Counter(one["type"] for one in thread.entries.values())
    assert (kinds["command"], kinds["file_change"], kinds["assistant"]) == (3, 2, 5)
    assert thread.entries["call_example04"]["status"] == "Completed"
    kinds = {"compaction": 1, "mcp": 1, "web_search": 1, "unknown": 1}
    assert (thread.untyped, thread.decoded) == (kinds, 1)
    (counters,) = thread.tokens.values()
    assert (counters["input_tokens"], counters["output_tokens"]) == (12000, 800)
    other = sessions[COLLECTED]
    assert (other.rendered, other.untyped, other.decoded) == (1, {"unknown": 1}, 1)

    claude = sessions[CLAUDE]
    assert (len(claude.said), len(claude.queued)) == (2, 2)
    # One message stands in no copy, and the summary and the notice are none.
    assert claude.messages()[-1] == "And name the cause in the commit message."
    assert (len(claude.entries), len(claude.tokens)) == (2, 5)
    totals = Counter()
    for usage in claude.tokens.values():
        totals.update(usage)
    assert totals == {
        "input_tokens": 35,
        "cache_creation_input_tokens": 10420,
        "cache_read_input_tokens": 25990,
        "output_tokens": 290,
    }


def test_nothing_outside_a_log_holds_its_text() -> None:
    lines = [path.read_text() for path in (EXAMPLE / "sessions").rglob("*.jsonl")]
    said = [json.dumps(about, ensure_ascii=False) for _, about in logs()]
    for text in (*lines, *said):
        for private in ("README", "Sunday", "colour", "gęślą", "clock", "note"):
            assert private not in text
