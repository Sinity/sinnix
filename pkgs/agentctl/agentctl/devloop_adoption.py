"""Whether agents read recorded evidence about failed and slow runs.

Two sources, both reduced to typed facts before anything is stored. Receipts
are written as an inline read or a finished wait happens. Session transcripts
also cover the time before receipts existed. No command, message, path or SQL
is kept, and `adoption` itself is never a read.

A null fact is unknown, never "no".
"""

import hashlib
import json
import math
import os
import re
import statistics
import time
from bisect import bisect_right, insort
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime
from pathlib import Path

if __package__:
    from . import devloop_analysis as analysis
    from .lines import FAILURE_LINE
else:
    import devloop_analysis as analysis
    from lines import FAILURE_LINE

SCHEMA = """
CREATE TABLE IF NOT EXISTS reads(
 id TEXT PRIMARY KEY,at REAL,session TEXT,tool TEXT,verb TEXT,surface TEXT,ok INTEGER,
 run TEXT,job TEXT,task INTEGER,seconds REAL,parent TEXT);
CREATE TABLE IF NOT EXISTS answers(
 id TEXT PRIMARY KEY,at REAL,session TEXT,job TEXT,attempt INTEGER,task INTEGER,
 outcome TEXT,diagnostic INTEGER,hint TEXT,surface TEXT);
CREATE TABLE IF NOT EXISTS steps(
 id TEXT PRIMARY KEY,at REAL,session TEXT,job TEXT,attempt INTEGER,hint TEXT);
CREATE TABLE IF NOT EXISTS prompts(session TEXT PRIMARY KEY,at REAL);
CREATE TABLE IF NOT EXISTS transcripts(
 path TEXT PRIMARY KEY,session TEXT,harness TEXT,first REAL,through REAL);
CREATE INDEX IF NOT EXISTS transcript_sessions ON transcripts(session);
CREATE INDEX IF NOT EXISTS read_times ON reads(at);
CREATE INDEX IF NOT EXISTS answer_jobs ON answers(job);
"""

PROJECTS = ("polylogue", "sinex", "polylogue_sinex_common", "sinnix")
READ_VERBS = frozenset(
    "history inventory coverage query show metrics overlap compare tests profile eta trend cost".split()
)
SUCCESS = ("success", "passed", "completed")
STOPPED = ("cancelled", "interrupted", "running", None)
FACT = "devloop.eligible.v1"

# --- receipts ---------------------------------------------------------------


def receipts_path(state=None):
    state = state or os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(state) / "devloop/receipts.jsonl"


def caller():
    for name in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
        if value := os.environ.get(name, "").strip():
            return value[:128]
    return None


def receipt(**fields):
    """Append one record. Telemetry never fails or delays what it observes."""
    row = {"v": 1, "at": round(time.time(), 3), "session": caller(), **fields}
    row = {k: v for k, v in row.items() if v is not None}
    try:
        path = receipts_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # One short append is atomic, so concurrent sessions need no lock.
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, json.dumps(row, separators=(",", ":")).encode() + b"\n")
        finally:
            os.close(fd)
    except OSError:
        pass


def told(job, attempt):
    """Whether this session was just pointed further for this attempt. Without
    a session only the last ten minutes count, for a reader paging a log."""
    session = caller()
    try:
        with receipts_path().open("rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - 65536))
            lines = f.read().splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if (
            row["kind"] in ("step", "answer")
            and row.get("hint")
            and (row.get("job"), row.get("attempt")) == (job, attempt)
            and row.get("session") == session
            and (session or row["at"] > time.time() - 600)
        ):
            return True
    return False


def read_receipt(words, envelope, seconds):
    """Record an evidence read by its verb and target, never its other words."""
    words = [word for word in words if word != "--agent"]
    verb = words[0] if words else None
    if verb not in READ_VERBS or "help" in envelope:
        return
    ok = envelope["ok"]
    found = target(" ".join(words[1:])) if verb != "query" else {}
    if not ok:
        # An unresolved name is whatever was typed. Only numbers are safe.
        found.pop("job", None)
    receipt(
        kind="read",
        verb=verb,
        ok=ok,
        error=None if ok else envelope["error"]["kind"],
        seconds=round(seconds, 3),
        parent=os.environ.get("DEVKIT_JOB_ID"),
        **found,
    )


def answer_receipt(job, diagnostic, hint):
    if not job.get("terminal") or not job.get("job_id"):
        return
    receipt(
        kind="answer",
        job=job["job_id"],
        attempt=job.get("attempt"),
        task=job.get("task_id"),
        outcome=(job.get("outcome") or {}).get("outcome") or job.get("phase"),
        diagnostic=diagnostic,
        hint=hint,
    )


# A stated cause, in Rust, Python or Lean output. A line that only says that
# something failed is not one.
CAUSE = re.compile(
    r"\berror(\[\w+\])?: (?!test run failed|could not compile|aborting due to)"
    r"|\w(Error|Exception): |^\s*(FAILED|failed:|FAIL) +\S|^\s*FAIL +\["
)


def answered(lines):
    """What a failed job's returned lines contained: (diagnostic, hint)."""
    hint = None
    diagnostic = False
    for line in lines:
        if "recorded as run " in line:
            if found := re.search(r"\b(why|history failures) \d+", line):
                hint = found[1].split()[0]
        elif CAUSE.search(line) or (
            FAILURE_LINE.search(line) and not line.startswith(("error", "warning"))
        ):
            diagnostic = True
    return diagnostic, hint


def ingest_receipt(db, row):
    ident = (
        "receipt:"
        + hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
    )
    if row["kind"] == "read":
        db.execute(
            "replace into reads values(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                ident,
                float(row["at"]),
                row.get("session"),
                "devloop",
                row["verb"],
                "job" if row.get("parent") else "inline",
                row["ok"],
                row.get("run"),
                row.get("job"),
                row.get("task"),
                row.get("seconds"),
                row.get("parent"),
            ),
        )
    elif row["kind"] == "answer":
        db.execute(
            "replace into answers values(?,?,?,?,?,?,?,?,?,'receipt')",
            (
                ident,
                float(row["at"]),
                row.get("session"),
                row["job"],
                row.get("attempt"),
                row.get("task"),
                row.get("outcome"),
                row.get("diagnostic"),
                row.get("hint"),
            ),
        )
    elif row["kind"] == "step":
        db.execute(
            "replace into steps values(?,?,?,?,?,?)",
            (
                ident,
                float(row["at"]),
                row.get("session"),
                row["job"],
                row.get("attempt"),
                row["hint"],
            ),
        )
    else:
        raise ValueError("unknown receipt")


# --- transcripts ------------------------------------------------------------

# Only these lines are parsed. Everything else in a transcript is skipped.
MARKS = (b"devloop", b"xtask", b"agentctl job")
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?(?:\n\s*\2\b|\Z)", re.S)
QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", re.S)
START = r"(?:^|[\n;&|({`]|\$\(|--\s|\b(?:then|do|else|time|exec|if|while)\s)\s*"
PREFIX = r"(?:(?:\w+=\S*|command|timeout(?:\s+-\S+)*\s+\S+|nice(?:\s+-n)?\s+\S+|env|direnv\s+exec\s+\S+|nix\s+develop(?:\s+\S+)??\s+(?:-c|--command))\s+)*"
REST = r"([^\n;&|)`]*)"
CALLS = tuple(
    (tool, re.compile(START + PREFIX + body + REST))
    for tool, body in (
        ("job", r"\S*agentctl\s+job\s+start\s+\S+\s+devloop\b[^\n;&|]*?\s--\s"),
        ("devloop", r"(?:\S*agentctl\s+devloop\b|(?:\S*python3?\s+)?\S*devloop\.py\b)"),
        ("why", r"(?:cargo\s+)?\S*xtask\s+why\b"),
        ("history", r"(?:cargo\s+)?\S*xtask\s+history\b"),
        ("log", r"\S*agentctl\s+job\s+logs\b"),
    )
)
MENTION = re.compile(
    r"agentctl devloop\b|xtask why\b|\bdevloop (?:profile|trend|eta|history|adoption)\b"
)
STANDING = re.compile(
    r"<system-reminder>.*?</system-reminder>|<INSTRUCTIONS>.*?</INSTRUCTIONS>", re.S
)


def target(text):
    """The run, job or task a read names. Shell variables stay unknown."""
    found = {}
    if m := re.search(r"--task[= ]+(\d{1,9})(?!\S)", text):
        found["task"] = int(m[1])
    if m := re.search(r"--job(?:-id)?[= ]+([\w.-]{1,128})(?!\S)", text):
        found["job"] = m[1]
    if m := re.search(
        r"(?<!\S)((?:devkit|xtask):[\w]{1,64}|job:[\w.-]{1,128}:\d+)(?!\S)", text
    ):
        found["run"] = m[1]
    return found


def calls(text):
    """The evidence reads a shell command makes, ignoring quoted text."""
    text = HEREDOC.sub("\n", text)
    # A script path is often held in a variable of the same command.
    for name in set(
        re.findall(r"\b(\w+)=(?:\"[^\"\n]*|'[^'\n]*|[^\s;]*)devloop\.py\b", text)
    ):
        text = re.sub(rf"\"?\$(?:{name}\b|\{{{name}\}})\"?", "devloop.py", text)
    text = QUOTED.sub(
        lambda m: (
            "devloop.py" if re.fullmatch(r".[^\n;&|]*/devloop\.py.", m[0]) else " Q "
        ),
        text,
    )
    for tool, pattern in CALLS:
        for m in pattern.finditer(text):
            rest = m[1]
            words = rest.split()
            found = target(rest)
            surface = "transcript"
            verb = None
            name = tool
            if tool in ("devloop", "job"):
                verb = next((w for w in words if w in READ_VERBS), None)
                if verb is None or {"-h", "--help"} & set(words):
                    continue
                name = "devloop"
                surface = "job" if tool == "job" else "transcript"
            elif {"-h", "--help"} & set(words):
                continue
            elif number := next(
                (w for w in words if re.fullmatch(r"\d{1,9}", w)), None
            ):
                if tool == "log":
                    found["task"] = int(number)
                else:
                    found["run"] = "devkit:" + number
            if tool == "history":
                verb = next(
                    (w for w in words if re.fullmatch(r"[a-z-]{1,24}", w)), None
                )
            yield {"tool": name, "verb": verb, "surface": surface, **found}


ANSWER = re.compile(
    r"job log: agentctl job logs (\d+) --job-id ([\w.-]+)(?: --attempt (\d+))?"
)
VERDICT = re.compile(r"^verdict ([a-z][a-z -]*?)(?=[,(\n]| \()", re.M)
SLOW = re.compile(
    r"^next \(unusually slow[^\n]*?agentctl devloop profile --task (\d+)", re.M
)


def answers(text):
    """The finished waits visible in one tool result."""
    slow = {int(m[1]) for m in SLOW.finditer(text)}
    starts = list(ANSWER.finditer(text))
    for index, m in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        body = text[m.end() : end]
        verdict = VERDICT.search(body)
        if not verdict:
            continue
        outcome = verdict[1].strip()
        if outcome == "wait timed out":
            continue
        diagnostic, hint = answered(
            line.removeprefix("  ") for line in body[: verdict.start()].splitlines()
        )
        if outcome in ("success", "succeeded"):
            diagnostic = None
            hint = "profile" if int(m[1]) in slow else None
        elif "next: agentctl job retry" in body[verdict.end() :]:
            hint = "retry"
        yield {
            "task": int(m[1]),
            "job": m[2],
            "attempt": int(m[3]) if m[3] else None,
            "outcome": outcome,
            "diagnostic": diagnostic,
            "hint": hint,
        }


def strings(value):
    """Text parts of a tool input or result, whatever the harness wraps it in."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif isinstance(value, dict):
        for name in ("text", "content", "output", "cmd", "command"):
            if name in value:
                yield from strings(value[name])


# A command is the value of `cmd`, or a template handed to a helper.
CODEX_CMD = re.compile(
    r"\bcmd[\"']?\s*:\s*(\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')|(`(?:\\.|[^`\\])*`)",
    re.S,
)


def unescape(text):
    return text.replace("\\n", "\n").replace('\\"', '"').replace("\\'", "'")


def commands(name, value):
    """Shell text from a tool call. Codex wraps commands in a JS or JSON call."""
    if isinstance(value, dict):
        yield from strings(value)
    elif isinstance(value, str):
        found = CODEX_CMD.findall(value)
        yield from (unescape((a or b)[1:-1]) for a, b in found)
        if not found and name in ("shell", "exec_command", "local_shell"):
            yield value


def claude_record(row):
    """Yield (kind, id, name, payload) for the parts of a record that count."""
    content = (row.get("message") or {}).get("content")
    if row.get("type") == "assistant" and isinstance(content, list):
        for part in content:
            if part.get("type") == "tool_use":
                yield "call", part["id"], part.get("name"), part.get("input")
    elif row.get("type") == "user":
        if isinstance(content, str):
            if not row.get("isMeta"):
                yield "message", None, None, content
            return
        for part in content or []:
            if part.get("type") == "tool_result":
                yield "result", part["tool_use_id"], None, part.get("content")
            elif part.get("type") == "text" and not row.get("isMeta"):
                yield "message", None, None, part["text"]


def codex_record(row):
    if row.get("type") != "response_item":
        return
    item = row["payload"]
    kind = item.get("type", "")
    if kind in ("function_call", "custom_tool_call"):
        yield (
            "call",
            item["call_id"],
            item.get("name"),
            item.get("arguments") or item.get("input"),
        )
    elif kind in ("function_call_output", "custom_tool_call_output"):
        yield "result", item["call_id"], None, item.get("output")
    elif kind == "message" and item.get("role") == "user":
        for text in strings(item.get("content")):
            if not text.startswith("# AGENTS.md instructions"):
                yield "message", None, None, text


# Forks repeat whole histories, and one record can hold inline media. Longer
# records than this are passed over in pieces, never held or parsed.
MAX_RECORD = 4 * 2**20


def records(stream):
    """Yield (line, end offset) for complete records. An oversized one gives
    its first piece only, without a newline."""
    end = stream.tell()
    while line := stream.readline(MAX_RECORD):
        size = len(line)
        whole = line.endswith(b"\n")
        if not whole and size < MAX_RECORD:
            return
        while not whole:
            piece = stream.readline(MAX_RECORD)
            if not piece:
                return
            size += len(piece)
            whole = piece.endswith(b"\n")
        end += size
        yield line, end


STAMP = re.compile(rb'"timestamp":"(\d{4}-[^"]{10,30})"')


def session_file(db, path, now):
    """Read what a transcript gained since last time. Forks repeat calls by ID,
    and the earliest record of a call wins."""
    codex = path.name.startswith("rollout-")
    session = path.stem[-36:] if codex else None
    with path.open("rb") as f:
        st = os.fstat(f.fileno())
        identity = f"session2/{st.st_dev}/{st.st_ino}"
        old = db.execute(
            "select offset from sources where path=? and identity=?",
            (str(path), identity),
        ).fetchone()
        offset = old[0] if old and old[0] <= st.st_size else 0
        f.seek(offset)
        first = None
        for line, offset in records(f):
            if first is None and (m := STAMP.search(line)):
                first = datetime.fromisoformat(m[1].decode()).timestamp()
            if session is None and (
                m := re.search(rb'"sessionId":"([\w-]{1,128})"', line)
            ):
                session = m[1].decode()
            if codex:
                if b'"type":"response_item"' not in line[:200]:
                    continue
            elif b'"type":"user"' not in line and b'"type":"assistant"' not in line:
                continue
            if not line.endswith(b"\n"):
                db.execute(
                    "replace into gaps values(?,?,?)",
                    (str(path), offset, "oversized transcript record"),
                )
                continue
            if not any(mark in line for mark in MARKS):
                continue
            try:
                row = json.loads(line)
                if "timestamp" not in row:
                    continue
                at = datetime.fromisoformat(row["timestamp"]).timestamp()
                record(db, row, at, session, codex)
            except (ValueError, KeyError, TypeError, AttributeError):
                db.execute(
                    "replace into gaps values(?,?,?)",
                    (str(path), offset, "transcript record"),
                )
        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    db.execute(
        "replace into sources values(?,?,?,?)",
        (str(path), identity, offset, st.st_size),
    )
    db.execute(
        """insert into transcripts values(?,?,?,?,?) on conflict(path) do update set
        session=coalesce(excluded.session,session),first=min(coalesce(first,excluded.first),
        coalesce(excluded.first,first)),through=excluded.through""",
        (str(path), session, "codex" if codex else "claude", first, now),
    )


def record(db, row, at, session, codex):
    for kind, ident, name, payload in (codex_record if codex else claude_record)(row):
        if kind == "call":
            seen = 0
            for text in commands(name, payload):
                for call in calls(text):
                    db.execute(
                        """insert into reads values(?,?,?,?,?,?,null,?,?,?,null,null)
                        on conflict(id) do update set at=excluded.at,session=excluded.session
                        where excluded.at<at""",
                        (
                            f"call:{ident}:{seen}",
                            at,
                            session,
                            call["tool"],
                            call["verb"],
                            call["surface"],
                            call.get("run"),
                            call.get("job"),
                            call.get("task"),
                        ),
                    )
                    seen += 1
        elif kind == "result":
            text = "\n".join(strings(payload))
            if "\\n" in text and codex:
                text = unescape(text)
            for item in answers(text):
                db.execute(
                    """insert into answers values(?,?,?,?,?,?,?,?,?,'transcript')
                    on conflict(id) do update set at=excluded.at,session=excluded.session
                    where excluded.at<at""",
                    (
                        f"result:{ident}:{item['job']}:{item['attempt']}",
                        at,
                        session,
                        item["job"],
                        item["attempt"],
                        item["task"],
                        item["outcome"],
                        item["diagnostic"],
                        item["hint"],
                    ),
                )
            if ok := re.search(r'"schema": ?"devloop\.v1", ?"ok": ?(true|false)', text):
                db.execute(
                    "update reads set ok=? where id=? and tool='devloop'",
                    (ok[1] == "true", f"call:{ident}:0"),
                )
        elif MENTION.search(STANDING.sub("", payload)):
            db.execute(
                """insert into prompts values(?,?) on conflict(session) do update
                set at=min(at,excluded.at)""",
                (session, at),
            )


def session_files(days, now=None):
    now = now or time.time()
    home = Path.home()
    roots = (
        Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".config/claude")
        / "projects",
        Path(os.environ.get("CODEX_HOME") or home / ".codex") / "sessions",
    )
    found = []
    for root in roots:
        for directory, _, names in os.walk(root):
            for name in names:
                if name.endswith(".jsonl"):
                    path = Path(directory, name)
                    try:
                        st = path.stat()
                    except OSError:
                        continue
                    if st.st_mtime >= now - days * 86400:
                        found.append((path, st.st_size))
    return sorted(found)


def sessions(db, days):
    """Import evidence use from local transcripts, one file per transaction."""
    count = 0
    for path, _ in session_files(days):
        try:
            session_file(db, path, time.time())
        except OSError:
            continue
        db.commit()
        count += 1
    return count


# --- facts ------------------------------------------------------------------


def input_hash(row):
    """Identity of what a command ran on, or null when a part is unknown."""
    c = analysis.context(row)
    if (
        row["source"] != "devkit"
        or not c.get("git_tree")
        or not c.get("toolchain")
        or c.get("args") is None
        or c.get("observation_error")
        or str(c.get("failure") or "").startswith("checkout changed")
    ):
        return None, None, None
    # `dirty` is a content hash of the uncommitted edits, not a flag.
    source = analysis.checkout_id(json.dumps([c["git_tree"], c.get("dirty") or ""]))
    scope = analysis.checkout_id(
        json.dumps([row["project"], row["operation"], c["args"], c["toolchain"]])
    )
    return source, scope, source + scope


def same(a, b):
    return "unknown" if a is None or b is None else "same" if a == b else "changed"


class Slow:
    """The rule behind the slow hint, on what had finished by then."""

    def __init__(self):
        self.seen = defaultdict(lambda: deque(maxlen=60))

    def add(self, key, seconds):
        recent = sorted(self.seen[key])
        self.seen[key].append(seconds)
        if seconds <= 60 or len(recent) < 5:
            return False
        usual = statistics.median(recent)
        p90 = recent[math.ceil(0.9 * len(recent)) - 1]
        return p90 <= 4 * usual and seconds > max(p90, 1.5 * usual, usual + 60)


def facts(db, since, until, project=None, horizon=3600, now=None):
    """One row per failed or unusually slow job that ended in the window."""
    now = now or time.time()
    wanted = [project] if project else list(PROJECTS)
    marks = ",".join("?" * len(wanted))
    nested = defaultdict(list)
    success = {}
    for r in db.execute(
        f"""select * from runs where source='devkit' and project in ({marks})
        and started is not null order by started""",
        wanted,
    ):
        source, scope, whole = input_hash(r)
        item = {
            "row": r,
            "source": source,
            "scope": scope,
            "input": whole,
            "repeat_of": None,
            "end": r["started"] + (r["seconds"] or 0),
        }
        if whole:
            prior = success.get(whole)
            if prior and prior[1] <= r["started"]:
                item["repeat_of"] = prior[0]
            elif prior is None and r["status"] in SUCCESS and r["seconds"] is not None:
                success[whole] = (r["id"], item["end"])
        if r["job"]:
            nested[r["job"]].append(item)

    reads_by = defaultdict(list)
    for r in db.execute(
        # A queued read's own process may not know the session that queued it.
        """select id,at,tool,verb,surface,ok,run,job,task,coalesce(session,(select session
        from runs where source='agent' and job=parent and session is not null limit 1)) as session
        from reads where at between ? and ?""",
        (since - 60, until + horizon),
    ):
        for name in ("run", "job", "task"):
            if r[name] is not None:
                reads_by[name, r[name]].append(r)
        if r["run"] is None and r["job"] is None and r["task"] is None:
            reads_by["session", r["session"]].append(r)
    answered_by = defaultdict(list)
    for r in db.execute(
        "select * from answers where at between ? and ? order by at",
        (since - 60, until + horizon),
    ):
        answered_by[r["job"]].append(r)
    steps_by = defaultdict(list)
    for r in db.execute("select * from steps order by at"):
        steps_by[r["job"]].append(r)
    stepping = min((s[0]["at"] for s in steps_by.values()), default=math.inf)
    prompted = dict(db.execute("select session,at from prompts"))
    covered = dict(
        db.execute(
            "select session,max(through) from transcripts where session is not null group by session"
        )
    )

    runs = []
    slow = Slow()
    ended = sorted(
        (
            r
            for r in db.execute(
                f"""select * from runs where source='agent' and project in ({marks})
                and operation is not 'devloop' and started is not null and seconds is not null""",
                wanted,
            )
        ),
        key=lambda r: r["started"] + r["seconds"],
    )
    later = defaultdict(list)
    for r in ended:
        end = r["started"] + r["seconds"]
        children = [
            c
            for c in nested.get(r["job"], ())
            if r["started"] - 1 <= c["row"]["started"] <= end + 1
        ]
        failing = [c for c in children if c["row"]["status"] == "failed"]
        ok = r["status"] in SUCCESS
        child = max(
            (failing if not ok and failing else children),
            key=lambda c: c["row"]["seconds"] or 0,
            default=None,
        )
        run = {"row": r, "end": end, "children": children, "child": child}
        if r["session"]:
            insort(
                later[r["session"], r["project"]],
                (r["started"], r["id"], run),
                key=lambda x: x[:2],
            )
        if ok:
            trigger = (
                "slow"
                if slow.add((r["project"], r["operation"]), r["seconds"])
                else None
            )
        else:
            trigger = None if r["status"] in STOPPED else "failure"
        if trigger and since <= end < until:
            runs.append((trigger, run))

    # A read that names no run can only be about the latest event before it.
    following = {}
    latest = {}
    for _, run in reversed(runs):
        session = run["row"]["session"]
        following[run["row"]["id"]] = latest.get(session, math.inf)
        latest[session] = run["end"]
    for trigger, run in runs:
        yield fact(
            trigger,
            run,
            reads_by,
            answered_by.get(run["row"]["job"], ()),
            steps_by.get(run["row"]["job"], ()),
            stepping,
            prompted,
            covered,
            later,
            following[run["row"]["id"]],
            horizon,
            now,
        )


def fact(
    trigger,
    run,
    reads_by,
    told,
    steps,
    stepping,
    prompted,
    covered,
    later,
    following,
    horizon,
    now,
):
    r, end, child = run["row"], run["end"], run["child"]
    session = r["session"]
    limit = end + horizon
    told = [a for a in told if a["attempt"] in (None, r["attempt"])]
    # A session's own answer. Another session's wait informs only itself.
    own = [a for a in told if session is None or a["session"] == session]
    first = own[0] if own else None
    inline = {
        "diagnostic": None,
        "hint": next((a["hint"] for a in own if a["hint"]), None),
        "evidence": first["surface"] if first else None,
        "at": own[-1]["at"] if own else None,
    }
    if trigger == "failure" and own:
        inline["diagnostic"] = any(a["diagnostic"] for a in own)

    # The pointer after a log page, apart from what a finished wait returned.
    step = next(
        (
            s
            for s in steps
            if s["session"] == session
            and session
            and s["attempt"] in (None, r["attempt"])
            and s["at"] <= limit
        ),
        None,
    )
    log_step = {
        "shown": True if step else False if session and end >= stepping else None,
        "hint": step["hint"] if step else None,
        "at": step["at"] if step else None,
    }

    named = {("job", r["job"]), ("task", r["task"]), ("run", r["id"])}
    named |= {("run", c["row"]["id"]) for c in run["children"]}
    matches = {q["id"]: q for key in named for q in reads_by.get(key, ())}
    queries = []
    for q in sorted(matches.values(), key=lambda q: q["at"]):
        if not end - 5 <= q["at"] <= limit:
            continue
        item = {
            "at": q["at"],
            "tool": q["tool"],
            "verb": q["verb"],
            "surface": q["surface"],
            "ok": None if q["ok"] is None else bool(q["ok"]),
            "same_session": q["session"] == session
            if q["session"] and session
            else None,
        }
        twin = next(
            (
                p
                for p in queries
                if p["surface"] != item["surface"]
                and (p["tool"], p["verb"]) == (item["tool"], item["verb"])
                and p["same_session"] == item["same_session"]
                and abs(p["at"] - item["at"]) < 120
            ),
            None,
        )
        if twin:
            # The call and its receipt. The receipt knows the surface.
            if twin["surface"] == "transcript":
                twin["surface"] = item["surface"]
            twin["ok"] = item["ok"] if twin["ok"] is None else twin["ok"]
        else:
            queries.append(item)
    direct = [q for q in queries if q["tool"] != "log" and q["same_session"]]
    observed = covered.get(session, 0) if session else 0
    window = (
        "unknown"
        if session is None or not observed
        else "open"
        if limit > now
        else "complete"
        if observed >= limit
        else "unknown"
    )
    # A transcript shows the attempt. Only a returned document or a receipt
    # shows how it ended.
    access = (
        None
        if not direct
        else "succeeded"
        if any(q["ok"] for q in direct)
        else "attempted"
        if any(q["ok"] is None for q in direct)
        else "failed"
    )
    if direct:
        use = "read_failed" if access == "failed" else "read"
    elif session is None or not observed:
        use = "unknown"
    elif limit > now:
        use = "open"
    elif observed < limit:
        use = "unknown"
    elif any(q["tool"] == "log" and q["same_session"] for q in queries):
        use = "log_only"
    elif any(
        end <= q["at"] <= min(limit, following)
        for q in reads_by.get(("session", session), ())
    ):
        use = "untargeted"
    else:
        use = "none"

    origin = None
    if direct and observed:
        at = direct[0]["at"]
        hinted = any(
            a["at"] <= at
            and (a["hint"], direct[0]["tool"])
            in (("why", "why"), ("history", "history"), ("profile", "devloop"))
            for a in (*own, *([step] if step else ()))
        )
        origin = (
            "prompted"
            if prompted.get(session, math.inf) <= at
            else "hinted"
            if hinted
            else "other_action"
            if any(
                a["hint"] and a["at"] <= at for a in (*own, *([step] if step else ()))
            )
            else "unprompted"
        )

    return {
        "schema": FACT,
        "id": r["id"],
        "trigger": trigger,
        "project": r["project"],
        "operation": r["operation"],
        "status": r["status"],
        "ended": round(end, 3),
        "seconds": r["seconds"],
        "session": session,
        "task": r["task"],
        "job": r["job"],
        "devkit_run": child["row"]["id"] if child else None,
        "input": child["input"] if child else None,
        "inline": inline,
        "log_step": log_step,
        "window": window,
        "use": use,
        "access": access,
        "queries": queries[:8],
        "origin": origin,
        "retry": retry(run, later, limit),
        "repeat_of": child["repeat_of"] if child else None,
    }


def retry(run, later, limit):
    """The session's next run of the same command, on whatever input."""
    r, child = run["row"], run["child"]
    rows = later.get((r["session"], r["project"]), ()) if r["session"] else ()
    at = bisect_right(rows, run["end"], key=lambda x: x[0])
    for started, ident, other in rows[at:]:
        if started > limit:
            return None
        peer = other["child"]
        if child and peer:
            if child["row"]["operation"] != peer["row"]["operation"]:
                continue
        elif child or peer or other["row"]["operation"] != r["operation"]:
            continue
        a, b = child or {}, peer or {}
        return {
            "id": ident,
            "started": round(started, 3),
            "seconds": other["row"]["seconds"],
            "status": other["row"]["status"],
            "input": same(a.get("input"), b.get("input")),
            "source": same(a.get("source"), b.get("source")),
            "scope": same(a.get("scope"), b.get("scope")),
        }
    return None


# --- summary ----------------------------------------------------------------


def share(count, total):
    """A count with its denominator and a 95% Wilson interval."""
    result = {"n": count, "of": total}
    if total:
        z = 1.96
        p = count / total
        middle = p + z * z / (2 * total)
        spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
        scale = 1 + z * z / total
        result["share"] = round(p, 3)
        result["ci95"] = [
            round(max(0, (middle - spread) / scale), 3),
            round(min(1, (middle + spread) / scale), 3),
        ]
    return result


def summarize(rows):
    """Shares come only from jobs whose whole follow-up window was seen. A read
    counts at once and its absence only at the end, so a younger job could add
    to the numerator but never to the denominator."""
    seen = [r for r in rows if r["window"] == "complete"]
    early = [r for r in rows if r["window"] != "complete" and r["access"]]
    hinted = [r for r in seen if r["inline"]["hint"]]
    answers = [r for r in seen if r["inline"]["evidence"]]
    reads = [r for r in seen if r["access"]]
    return {
        "eligible": len(rows),
        "attributed": sum(r["session"] is not None for r in rows),
        "window": dict(Counter(r["window"] for r in rows)),
        "sessions": len({r["session"] for r in seen}),
        "devkit_recorded": sum(r["devkit_run"] is not None for r in seen),
        "read_evidence": share(sum(r["use"] == "read" for r in seen), len(seen)),
        "use": dict(Counter(r["use"] for r in seen)),
        "access": dict(Counter(r["access"] for r in reads)),
        "origin": dict(Counter(r["origin"] for r in reads)),
        "early_reads": {
            "n": len(early),
            "access": dict(Counter(r["access"] for r in early)),
            "origin": dict(Counter(r["origin"] or "unknown" for r in early)),
        },
        "answer_seen": share(len(answers), len(seen)),
        "hint_shown": share(len(hinted), len(answers)),
        "read_after_hint": share(sum(r["use"] == "read" for r in hinted), len(hinted)),
        "run_s": round(sum(r["seconds"] for r in rows)),
    }


def followed(row):
    """Whether the session did what the log step named, after it was shown."""
    step = row["log_step"]
    if step["hint"] == "wait":
        return (row["inline"]["at"] or 0) >= step["at"]
    return any(
        q["at"] >= step["at"] and q["same_session"] and q["tool"] == step["hint"]
        for q in row["queries"]
    )


def failures(rows):
    out = summarize(rows)
    seen = [r for r in rows if r["window"] == "complete"]
    told = [r for r in seen if r["inline"]["diagnostic"] is not None]
    out["cause_returned_inline"] = share(
        sum(r["inline"]["diagnostic"] for r in told), len(told)
    )
    out["neither_returned_nor_read"] = share(
        sum(r["use"] == "none" and not r["inline"]["diagnostic"] for r in told),
        len(told),
    )
    logged = [
        r
        for r in seen
        if r["log_step"]["shown"] is not None
        and any(q["tool"] == "log" and q["same_session"] for q in r["queries"])
    ]
    out["log_step_shown"] = share(
        sum(r["log_step"]["shown"] for r in logged), len(logged)
    )
    pointed = [r for r in seen if r["log_step"]["shown"]]
    out["followed_log_step"] = share(sum(map(followed, pointed)), len(pointed))
    retries = [r for r in seen if r["retry"]]
    out["retried"] = {
        **share(len(retries), len(seen)),
        "run_s": round(sum(r["retry"]["seconds"] or 0 for r in retries)),
        "passed": sum(r["retry"]["status"] in SUCCESS for r in retries),
        "source": dict(Counter(r["retry"]["source"] for r in retries)),
        "unchanged_input": dict(
            Counter(
                r["retry"]["status"] for r in retries if r["retry"]["input"] == "same"
            )
        ),
    }
    out["passed_earlier_on_same_input"] = sum(r["repeat_of"] is not None for r in seen)
    return out


def reuse(db, since, until, projects):
    """Commands run again on an input that had already passed."""
    out = {}
    for project in projects:
        passed = {}
        count = known = repeats = 0
        seconds = 0.0
        for r in db.execute(
            """select * from runs where source='devkit' and project=? and started<?
            and seconds is not null order by started""",
            (project, until),
        ):
            whole = input_hash(r)[2]
            inside = r["started"] >= since
            count += inside
            if not whole:
                continue
            known += inside
            if inside and passed.get(whole, math.inf) <= r["started"]:
                repeats += 1
                seconds += r["seconds"]
            if r["status"] in SUCCESS:
                passed.setdefault(whole, r["started"] + r["seconds"])
        if count:
            out[project] = {
                "runs": count,
                "input_unknown": count - known,
                "repeats": share(repeats, known),
                "repeat_s": round(seconds),
            }
    return out


def period(db, since, until, project, horizon, now):
    rows = list(facts(db, since, until, project, horizon, now))
    projects = [project] if project else PROJECTS
    out = {
        "since": iso(since),
        "until": iso(until),
        "failures": {},
        "slow": {},
        "reuse": reuse(db, since, until, projects),
    }
    for name in projects:
        failed = [r for r in rows if r["project"] == name and r["trigger"] == "failure"]
        slow = [r for r in rows if r["project"] == name and r["trigger"] == "slow"]
        if failed:
            out["failures"][name] = failures(failed)
        if slow:
            out["slow"][name] = summarize(slow)
    out["direct_failures_unattributed"] = dict(
        db.execute(
            """select project,count(*) from runs where source='devkit' and job is null
            and status='failed' and started>=? and started<? and (? is null or project=?)
            and project in (select value from json_each(?)) group by project""",
            (since, until, project, project, json.dumps(PROJECTS)),
        )
    )
    return out


def compact(value):
    """Leave out parts nothing fell into, to stay within the document's size."""
    if not isinstance(value, dict) or "of" in value:
        return value
    items = ((k, compact(v)) for k, v in value.items())
    return {
        k: v
        for k, v in items
        if not (isinstance(v, dict) and (not v or v.get("of") == 0 or v == {"n": 0}))
    }


def iso(value):
    return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def moment(value, now):
    if m := re.fullmatch(r"(\d{1,4})([hd])", value):
        return now - int(m[1]) * (3600 if m[2] == "h" else 86400)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(
            "times are 12h, 7d or ISO 8601, like 2026-12-27T08:00Z"
        ) from None
    return (parsed if parsed.tzinfo else parsed.astimezone()).timestamp()


def coverage(db, since, until):
    """What the measurement could see, and how its two sources agree."""
    seen = {
        harness: {"files": n, "sessions": s, "through": iso(t)}
        for harness, n, s, t in db.execute(
            """select harness,count(*),count(distinct session),max(through)
            from transcripts where through>=? group by harness""",
            (since,),
        )
    }
    through = db.execute("select max(through) from transcripts").fetchone()[0]
    began = db.execute(
        """select min(at) from (select at from reads where id glob 'receipt:*'
        union all select at from answers where surface='receipt')"""
    ).fetchone()[0]
    agree = Counter()
    if began and through:
        window = (max(since, began), min(until, through))
        found = list(
            db.execute(
                """select * from reads where tool='devloop' and session is not null
                and surface<>'job' and at between ? and ? order by at""",
                window,
            )
        )
        texts = [r for r in found if not r["id"].startswith("receipt:")]
        for r in found:
            if not r["id"].startswith("receipt:"):
                continue
            twin = next(
                (
                    t
                    for t in texts
                    if (t["session"], t["verb"]) == (r["session"], r["verb"])
                    and -5 <= r["at"] - t["at"] < 120
                ),
                None,
            )
            agree["both" if twin else "receipt_only"] += 1
            if twin:
                texts.remove(twin)
        agree["transcript_only"] = len(texts)
    jobs = db.execute(
        """select count(*),count(session) from runs where source='agent' and operation='devloop'
        and started>=? and started<?""",
        (since, until),
    ).fetchone()
    reads = Counter()
    for tool, surface, n in db.execute(
        """select tool,case when id glob 'receipt:*' then surface||' receipt' else surface end,count(*)
        from reads where at>=? and at<? group by 1,2""",
        (since, until),
    ):
        reads[f"{tool} {surface}"] = n
    return {
        "transcripts": seen,
        "receipts_since": iso(began) if began else None,
        "receipt_agreement": dict(agree),
        "all_reads": dict(reads),
        "queued_devloop_jobs": {"n": jobs[0], "with_session": jobs[1]},
    }


LIMITS = (
    "Observational. Periods differ in work, agents and code. Shares cover only jobs whose "
    "whole follow-up window was seen. early_reads are counts without a denominator. read means "
    "the job's own session named that run in devloop, why or history. access attempted is known "
    "only from the command. log_only and untargeted are weak signals, not adoption. origin "
    "other_action read something else than a shown hint named. prompted followed a message naming "
    "the command. Probes of these tools count as reads. An answer cut by a pipe or a read inside a "
    "script is missed. run_s is job time, not a saving."
)


def report(db, args):
    now = time.time()
    since = moment(args.since, now)
    until = moment(args.until, now) if args.until else now
    horizon = args.horizon * 60
    if not since < until:
        raise ValueError("--since must be before --until")
    if args.facts:
        rows = sorted(
            facts(db, since, until, args.project, horizon, now),
            key=lambda r: -r["ended"],
        )
        yield from rows[: args.limit]
        return
    yield {
        "horizon_minutes": args.horizon,
        "coverage": coverage(db, since, until),
        "limits": LIMITS,
        "next": [
            analysis.command("adoption", "--facts", "--limit", 10),
            "agentctl job start sinnix devloop --wait -- refresh --sessions 7",
        ],
    }
    if args.split:
        split = moment(args.split, now)
        if not since < split < until:
            raise ValueError("--split must lie between --since and --until")
        # A window that crosses the split belongs to neither side.
        yield {
            "period": "before",
            **compact(period(db, since, split, args.project, horizon, split)),
        }
        yield {
            "period": "after",
            **compact(period(db, split, until, args.project, horizon, now)),
        }
    else:
        yield {
            "period": "all",
            **compact(period(db, since, until, args.project, horizon, now)),
        }
