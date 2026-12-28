"""What an agent did after a check returned, as typed steps without any text.

An episode starts where a session's transcript first shows the result of a
queued check. It joins the index's measured runs with the transcript's order
of events. Text is read here only to classify it: a state holds words from
closed lists, flags and capped counts, so neither a path, a message nor an
instruction in a log can be carried further.
"""

from __future__ import annotations

import json
import re
import sqlite3
from bisect import bisect_left
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path

from compression import zstd

STEPS = (
    "evidence",  # read the log, the run's diagnosis or a profile of it
    "cites",  # the agent's own words name something the diagnostic names
    "says",  # other words of the agent
    "edit_named",  # changed a file or a name the diagnostic names
    "edit",  # changed another file
    "rerun_same",  # same check on identical input
    "rerun_changed",  # same check on changed input
    "rerun",  # same operation, input not recorded or not comparable
    "check_other",  # another check
    "command",  # any other tool call
    "user",  # a new message from outside
    "compacted",  # the conversation was summarized
)
STAGES = ("test", "build", "lint", "format", "database", "other")
MAX_STEPS = 24
OPEN_SECONDS = 6 * 3600
# Codex rows can hold inline media or a whole copied history: tens of MB.
MOST_ROW = 1 << 20
CHUNK = 1 << 18
# Clocks and write order disagree by less than this.
SLACK = 900

EVIDENCE = re.compile(
    r"xtask why|agentctl job (?:logs|wait|get|result)\b|agentctl devloop (?:profile|trend|show|tests|metrics|eta)"
    r"|output\.log"
)
WRITES = re.compile(
    r"sed -i|write_text|\.write\(|\btee\b|apply_patch|git (?:apply|checkout|restore)|cargo fmt|(?:cat|printf|echo)\b[^\n|]*>"
)
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{5,}")
JOB = re.compile(r"[a-z][a-z0-9_-]{8,}")
FILE = re.compile(r"[A-Za-z0-9_-]+\.[a-z]{1,5}\b")
STAMP = re.compile(rb'"timestamp":\s*"(\d{4}-\d\d-\d\dT[0-9:.]+(?:Z|[+-]\d\d:\d\d))"')
# A plain word in a diagnostic says nothing when it returns later.
IDENTIFIER = re.compile(r"[a-z0-9]_[a-z0-9]|[a-z][A-Z]|^E\d{4}$|[A-Z]_[A-Z]")


def stage(failure):
    text = (failure or "").split(":", 1)[0]
    if text == "test":
        return "test"
    if "build" in text or text == "compile":
        return "build"
    if text in ("clippy", "lint"):
        return "lint"
    if text in ("fmt", "format"):
        return "format"
    if "database" in text:
        return "database"
    return "other"


def attempts(index, devkit, since, session=None):
    """Checks that a session queued, with their input identity and failures.

    The committed tree alone does not identify an input: `dirty` hashes the
    uncommitted changes. A run whose checkout changed underneath has none.
    """
    rows = index.execute(
        """select d.id,d.job,a.task,a.session,d.project,d.operation,d.status,d.started,d.seconds,d.context
        from runs d join runs a on a.job=d.job and a.source='agent' and a.attempt=1
        where d.source='devkit' and a.session is not null and d.started>=?
        and (? is null or a.session=?) order by d.started,d.id""",
        (since, session, session),
    ).fetchall()
    found, seen = [], set()
    for row in rows:
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        context = json.loads(row["context"] or "{}")
        failure = context.get("failure") or ""
        tree = context.get("git_tree")
        stable = bool(tree) and "checkout changed" not in failure
        run = {
            k: row[k]
            for k in (
                "id",
                "job",
                "task",
                "session",
                "project",
                "operation",
                "status",
                "started",
            )
        }
        run.update(
            seconds=row["seconds"],
            ended=row["started"] + (row["seconds"] or 0),
            stage=stage(failure),
            args=context.get("args"),
            input=(
                (tree, context.get("dirty"), context.get("toolchain"))
                if stable
                else None
            ),
            failures=frozenset(),
            files=frozenset(),
            words=frozenset(),
        )
        found.append(run)
    for run in found:
        if run["status"] == "failed":
            name_failures(index, devkit, run)
    return found


def name_failures(index, devkit, run):
    failures, files, words = set(), set(), set()
    for signature, file, code, message in index.execute(
        "select signature,file,code,message from diagnostics where run=? and level='error'",
        (run["id"],),
    ):
        failures.add(signature)
        if file:
            files.add(Path(file).name)
        words.update(WORD.findall(message or ""))
        if code:
            words.add(code.rsplit("::", 1)[-1])
    number = run["id"].partition(":")[2]
    for binary, name in devkit.execute(
        """select b.binary,n.name from test_results r join test_names n on n.id=r.name
        join test_binaries b on b.id=r.binary where r.run=? and r.status='failed'""",
        (number,),
    ):
        failures.add(f"{binary} {name}")
        words.add(name.rsplit("::", 1)[-1])
    run.update(
        failures=frozenset(failures),
        files=frozenset(files),
        words=frozenset(w for w in words if IDENTIFIER.search(w)),
    )


def moment(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except TypeError, ValueError:
        return None


def blocks(content):
    if isinstance(content, str):
        return content
    return "\n".join(
        str(part.get("text", ""))
        for part in content or ()
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    )


class Reader:
    """Rows of one transcript in a time range, within fixed memory.

    A row above MOST_ROW is passed over in chunks and only its first bytes
    are returned, so a summary row still counts while media does not. Plain
    files are entered by bisecting on row times. Compressed ones have no
    index and are read from the start.
    """

    def __init__(self, path, tail=None):
        self.path = path
        self.tail = tail
        self.read = 0
        self.oversized = 0

    def row(self, file):
        head = file.readline(MOST_ROW)
        self.read += len(head)
        if len(head) < MOST_ROW or head.endswith(b"\n"):
            return head, True
        self.oversized += 1
        while part := file.readline(CHUNK):
            self.read += len(part)
            if part.endswith(b"\n"):
                break
        return head[:400], False

    def enter(self, file, since):
        low, high = 0, self.path.stat().st_size
        # Probes may cross huge rows, all together an eighth of the file.
        allowance = high // 8
        while high - low > 4 * CHUNK:
            middle = (low + high) // 2
            file.seek(middle)
            before = self.read
            at = self.probe(file, allowance)
            allowance -= self.read - before
            # An unknown time means starting earlier, which only reads more.
            if at is None or at >= since:
                high = middle
            else:
                low = middle
        file.seek(low)
        if low:
            self.row(file)

    def probe(self, file, allowance):
        """The time of the next row that has one, within the allowance."""
        stop = self.read + max(allowance, CHUNK)
        fresh = False
        while self.read < stop:
            part = file.readline(CHUNK // 4)
            if not part:
                break
            self.read += len(part)
            if fresh and (at := row_time(part)) is not None:
                return at
            fresh = part.endswith(b"\n")
        return None

    def rows(self, since, until):
        packed = self.path.suffix == ".zst"
        with zstd.open(self.path, "rb") if packed else self.path.open("rb") as file:
            if packed and self.tail:
                return
            if self.tail:
                # A live hook reads the end once, whatever the file's size.
                start = max(0, self.path.stat().st_size - self.tail)
                file.seek(start)
                if start:
                    self.row(file)
            elif not packed:
                self.enter(file, since - SLACK)
            while True:
                row, whole = self.row(file)
                if not row:
                    return
                at = row_time(row)
                if at is None or at < since:
                    continue
                if at > until + SLACK:
                    return
                if at <= until:
                    yield at, row, whole


def row_time(row):
    found = STAMP.search(row)
    return moment(found[1].decode()) if found else None


def vocabulary(runs):
    """Every name an event can be matched by. All other text is dropped."""
    names = set()
    for run in runs:
        if run["failures"]:
            names |= run["words"] | run["files"] | {run["job"]}
    return names


def events(reader, since, until, names):
    """(time, kind, mentions) of one conversation, Claude Code or Codex.

    Kinds: evidence, command, edit, result, words, user, compacted. Mentions
    are the given names the event contains. No text leaves this function. A
    malformed row is skipped, because a live transcript can end in one.
    """
    delegated = reader.path.parent.name == "subagents"
    for at, row, whole in reader.rows(since, until):
        if not whole:
            if b'"type":"compacted"' in row:
                yield at, "compacted", frozenset()
            continue
        # Most of a Codex transcript is interface state, repeated per turn.
        if b'"type":"event_msg"' in row[:200] or b'"type":"world_state"' in row[:200]:
            continue
        try:
            record = json.loads(row)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get("isSidechain") and not delegated:
            continue
        payload = record.get("payload")
        found = (
            codex_events(record.get("type"), payload)
            if isinstance(payload, dict)
            else claude_events(record)
        )
        for kind, text in found:
            mentions = frozenset(
                names.intersection(
                    (*WORD.findall(text), *JOB.findall(text), *FILE.findall(text))
                )
            )
            if kind == "call":
                kind = (
                    "edit"
                    if WRITES.search(text)
                    else "evidence"
                    if EVIDENCE.search(text)
                    else "command"
                )
            yield at, kind, mentions


def claude_events(record):
    if record.get("subtype") == "compact_boundary":
        yield "compacted", ""
        return
    message = record.get("message")
    if not isinstance(message, dict) or record.get("isCompactSummary"):
        return
    content = message.get("content")
    speaks = record.get("type") == "user" and not record.get("isMeta")
    if isinstance(content, str):
        if speaks and not content.lstrip().startswith("<"):
            yield "user", ""
        return
    parts = [part for part in content or () if isinstance(part, dict)]
    # Reminders and hook output travel beside a tool result.
    if any(part.get("type") == "tool_result" for part in parts):
        speaks = False
    for part in parts:
        kind = part.get("type")
        if kind == "tool_use":
            given = part.get("input") or {}
            if part.get("name") in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                yield "edit", json.dumps(given, ensure_ascii=False)
            else:
                yield "call", str(given.get("command") or "")
        elif kind == "tool_result":
            yield "result", blocks(part.get("content"))
        elif kind == "text":
            text = str(part.get("text", ""))
            if record.get("type") == "assistant":
                yield "words", text
            elif speaks and not text.lstrip().startswith("<"):
                yield "user", ""


def codex_events(record, payload):
    kind = payload.get("type")
    if record == "compacted":
        yield "compacted", ""
    elif record != "response_item":
        return
    elif kind in ("function_call", "custom_tool_call", "local_shell_call"):
        text = str(
            payload.get("arguments")
            or payload.get("input")
            or payload.get("action")
            or ""
        )
        yield "edit" if "*** Begin Patch" in text else "call", text
    elif kind in ("function_call_output", "custom_tool_call_output"):
        output = payload.get("output")
        yield "result", output if isinstance(output, str) else blocks(output)
    elif kind == "message":
        text = blocks(payload.get("content"))
        if payload.get("role") == "assistant":
            yield "words", text
        elif payload.get("role") == "user" and not text.lstrip().startswith(
            ("<", "# AGENTS")
        ):
            yield "user", ""


def step(kind, mentions, run):
    """The one closed word for an event, or None for a tool result."""
    named = bool(mentions & (run["words"] | run["files"]))
    return {
        "result": None,
        "words": "cites" if mentions & run["words"] else "says",
        "edit": "edit_named" if named else "edit",
    }.get(kind, kind)


def related(before, after):
    return (before["project"], before["operation"]) == (
        after["project"],
        after["operation"],
    )


def repeated(before, after):
    """Whether the later run failed with something the earlier one failed with.

    None when either failure named nothing that could be compared.
    """
    if after["status"] == "passed":
        return False
    if after["status"] != "failed" or not before["failures"] or not after["failures"]:
        return None
    return bool(before["failures"] & after["failures"])


def history(runs, index):
    """Measured facts about the attempts up to and including one failure."""
    run = runs[index]
    earlier = [r for r in runs[:index] if related(r, run)]
    streak = 1
    same = 0
    for r in reversed(earlier):
        if r["status"] != "failed":
            break
        streak += 1
        if r["failures"] & run["failures"]:
            same += 1
    last = earlier[-1] if earlier else None
    return {
        "stage": run["stage"],
        "failures": min(len(run["failures"]), 50),
        "failed_in_a_row": min(streak, 10),
        "same_failure_before": min(same, 10),
        "input_changed_since_last": (
            None
            if last is None or not last["input"] or not run["input"]
            else last["input"] != run["input"]
        ),
        "minutes": min(int((run["seconds"] or 0) // 60), 120),
    }


def attempt_word(run, later):
    if not run["input"] or not later["input"] or run["args"] != later["args"]:
        return "rerun"
    return "rerun_same" if run["input"] == later["input"] else "rerun_changed"


def trace(timeline, run, runs, until=None):
    """Steps after the result of `run` appeared, up to the next attempt of the
    same operation, and whether that result showed why it failed.

    Later checks come from the index: agents start them from scripts, where
    no command line shows one.
    """
    shown, steps = None, []
    checks = [
        (r["started"], "check", r)
        for r in runs
        if r["started"] > run["ended"] and r["project"] == run["project"]
    ]
    begin = bisect_left(timeline, run["ended"] - 1, key=lambda e: e[0])
    limit = run["ended"] + OPEN_SECONDS
    stop = bisect_left(
        timeline, limit if until is None else min(until, limit), key=lambda e: e[0]
    )
    if checks and related(run, checks[0][2]) and shown is None:
        # Nothing past the next attempt is read.
        stop = min(stop, bisect_left(timeline, checks[0][0], key=lambda e: e[0]))
    checks = [c for c in checks if until is None or c[0] <= until]
    for _, kind, text in sorted([*timeline[begin:stop], *checks], key=lambda e: e[0]):
        if kind == "check":
            if shown is None:
                # A later check began before this result was read.
                if related(run, text):
                    break
                continue
            if not related(run, text):
                word = "check_other"
            else:
                steps.append(attempt_word(run, text))
                break
        elif shown is None:
            if kind == "result":
                if text & run["words"] or run["job"] in text:
                    shown = bool(text & run["words"])
            continue
        else:
            word = step(kind, text, run)
        if word and (
            not steps
            or steps[-1] != word
            or word in ("evidence", "cites", "edit_named", "check_other")
        ):
            steps.append(word)
    # The newest steps decide what an attempt rests on.
    return shown, steps[-MAX_STEPS:]


def transcripts(session, home):
    """The session's conversation and those of the agents it delegated to,
    whose checks carry the same session ID."""
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", session or ""):
        return []
    return [
        path
        for pattern in (
            f".config/claude/projects/*/{session}.jsonl",
            f".config/claude/projects/*/{session}/subagents/*.jsonl",
            f".codex/sessions/*/*/*/*{session}.jsonl",
            f".codex/sessions/*/*/*/*{session}.jsonl.zst",
        )
        for path in home.glob(pattern)
    ]


def shown_in(timelines, runs):
    """Give each check to the conversation that first saw its result."""
    if len(timelines) == 1:
        return [(timelines[0], runs)]
    owned = [[] for _ in timelines]
    for run in runs:
        seen = []
        for number, timeline in enumerate(timelines):
            begin = bisect_left(timeline, run["ended"] - 1, key=lambda e: e[0])
            for at, kind, text in timeline[begin:]:
                if at > run["ended"] + OPEN_SECONDS:
                    break
                if kind == "result" and run["job"] in text:
                    seen.append((at, number))
                    break
        if seen:
            owned[min(seen)[1]].append(run)
    return list(zip(timelines, owned, strict=False))


def by_session(runs):
    grouped = defaultdict(list)
    for run in runs:
        grouped[run["session"]].append(run)
    return grouped


def episodes(timeline, runs):
    """Every failed check whose result a conversation shows."""
    for index, run in enumerate(runs):
        if run["status"] != "failed" or not run["failures"]:
            continue
        shown, steps = trace(timeline, run, runs)
        if shown is None:
            continue
        following = next((r for r in runs[index + 1 :] if related(run, r)), None)
        yield {
            "run": run["id"],
            "session": run["session"],
            "started": run["started"],
            "state": history(runs, index) | {"diagnostic_shown": shown, "steps": steps},
            "outcome": {
                "recurs": repeated(run, following) if following else None,
                "asks": asks(steps),
                "same_input": (
                    None
                    if not following or not run["input"] or not following["input"]
                    else following["input"] == run["input"]
                ),
                "next_status": following["status"] if following else None,
            },
        }


def asks(steps):
    """Whether evidence was read before the agent changed or reran anything."""
    for word in steps:
        if word == "evidence":
            return True
        if word.startswith(("edit", "rerun", "check")):
            return False
    return None


def open_failures(timeline, runs):
    """Failures still unresolved when a conversation was summarized, and
    whether the session came back to them."""
    for position, (at, kind, _) in enumerate(timeline):
        if kind != "compacted":
            continue
        latest = {}
        for index, run in enumerate(runs):
            if run["ended"] <= at:
                latest[run["project"], run["operation"], run["args"]] = index
        ends = timeline[-1][0]
        for index in latest.values():
            run = runs[index]
            if (
                run["status"] != "failed"
                or not run["failures"]
                or at - run["ended"] > OPEN_SECONDS
            ):
                continue
            shown, steps = trace(timeline, run, runs, until=at)
            if shown is None or ends - at < 600:
                continue
            after = {
                step(k, seen, run)
                for when, k, seen in timeline[position + 1 :]
                if when <= at + OPEN_SECONDS and k == "edit"
            }
            again = any(
                r["started"] > at
                and r["started"] <= at + OPEN_SECONDS
                and related(run, r)
                and (r["args"] == run["args"] or r["failures"] & run["failures"])
                for r in runs
            )
            others = sum(r["started"] > run["ended"] and r["ended"] <= at for r in runs)
            yield {
                "run": run["id"],
                "session": run["session"],
                "started": at,
                "state": history(runs, index)
                | {
                    "diagnostic_shown": shown,
                    "steps": steps,
                    "minutes_since": min(int((at - run["ended"]) // 60), 360),
                    "checks_since": min(others, 20),
                },
                "outcome": {"returns": again or "edit_named" in after},
            }


def readonly(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("pragma query_only=on")
    return db


def collect(state, home, since, session=None, each=map):
    """Episodes and open failures of retained transcripts, oldest first, with
    what is missing."""
    with (
        closing(readonly(state / "devloop/history.sqlite")) as index,
        closing(readonly(state / "devkit/runs.db")) as devkit,
    ):
        runs = attempts(index, devkit, since, session)
    grouped = by_session(runs)
    work, unread = [], 0
    for name, items in grouped.items():
        failed = sum(bool(r["failures"]) for r in items)
        if not failed:
            continue
        if paths := transcripts(name, home):
            work.append((sum(p.stat().st_size for p in paths), paths, items))
        else:
            unread += failed
    # The largest first, so that no worker starts one when the rest are done.
    work.sort(key=lambda w: -w[0])
    rows = {"episodes": [], "open_failures": []}
    read = unpacked = oversized = unreadable = 0
    for part in each(read_session, work):
        for name, found in rows.items():
            found.extend(part[name])
        read += part["read"]
        unpacked += part["unpacked"]
        oversized += part["oversized"]
        unreadable += part["unreadable"]
    for found in rows.values():
        found.sort(key=lambda row: (row["started"], row["run"]))
    everything = [r for items in grouped.values() for r in items]
    return rows, {
        "failed_checks": sum(r["status"] == "failed" for r in everything),
        "with_named_failure": sum(bool(r["failures"]) for r in everything),
        "without_transcript": unread,
        "sessions": len(work),
        "bytes_stored": sum(size for size, _, _ in work),
        "bytes_read": read,
        "bytes_unpacked": unpacked,
        "rows_too_large": oversized,
        "transcripts_unreadable": unreadable,
        "episodes": len(rows["episodes"]),
        "open_failures": len(rows["open_failures"]),
    }


def read_session(work, tail=None):
    """One session's transcripts, read once and only where a failure's
    aftermath can be."""
    _, paths, items = work
    failed = [r for r in items if r["failures"]]
    since = min(r["ended"] for r in failed) - 1
    until = max(r["ended"] for r in failed) + OPEN_SECONDS
    names = vocabulary(failed)
    timelines, read, unpacked, oversized, unreadable = [], 0, 0, 0, 0
    for path in paths:
        if path.stat().st_mtime < since:
            continue
        reader = Reader(path, tail)
        try:
            found = sorted(events(reader, since, until, names), key=lambda e: e[0])
        except OSError, zstd.ZstdError:
            # Counted, because a half-read conversation would look like one
            # where the agent did nothing more.
            unreadable += 1
            continue
        if path.suffix == ".zst":
            unpacked += reader.read
        else:
            read += reader.read
        oversized += reader.oversized
        if found:
            timelines.append(found)
    owned = shown_in(timelines, items)
    return {
        "episodes": [row for t, runs in owned for row in episodes(t, runs)],
        "open_failures": [row for t, runs in owned for row in open_failures(t, runs)],
        "read": read,
        "unpacked": unpacked,
        "oversized": oversized,
        "unreadable": unreadable,
    }
