"""Advisory judgments of what followed a failed check, with measured error.

A judgment has a closed set of answers and may abstain. It never permits,
refuses, starts or repeats anything. Facts come from devloop_episodes and are
returned beside the inference, never mixed with it.

Rules answer by default, on this machine. A paid model answers only in a
command that names it and a spending limit, and it receives nothing but the
encoded state: words from closed lists, flags and capped counts.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from . import devloop_episodes as evidence
else:
    import devloop_episodes as evidence

SCHEMA = "devloop.judgment.v1"
RUN = re.compile(r"devkit:[0-9]{1,12}")


@dataclass(frozen=True)
class Flag:
    pass


@dataclass(frozen=True)
class Count:
    most: int


@dataclass(frozen=True)
class Word:
    of: tuple[str, ...]


@dataclass(frozen=True)
class Words:
    of: tuple[str, ...]
    most: int


# Everything a state may hold. There is no free-text kind.
FIELDS = {
    "stage": Word(evidence.STAGES),
    "failures": Count(50),
    "failed_in_a_row": Count(10),
    "same_failure_before": Count(10),
    "input_changed_since_last": Flag(),
    "minutes": Count(120),
    "diagnostic_shown": Flag(),
    "steps": Words(evidence.STEPS, evidence.MAX_STEPS),
    "minutes_since": Count(360),
    "checks_since": Count(20),
}


class Refused(ValueError):
    """A state holds something outside the declared fields."""


def encode(state, fields):
    """The declared part of a state, or Refused. Unknown stays null."""
    encoded = {}
    for name in fields:
        value, kind = state.get(name), FIELDS[name]
        if value is None:
            encoded[name] = None
            continue
        # The value itself is not repeated: it may be the text to keep out.
        ok = {
            Flag: lambda value, kind: type(value) is bool,
            Count: lambda value, kind: type(value) is int and 0 <= value <= kind.most,
            Word: lambda value, kind: type(value) is str and value in kind.of,
            Words: lambda value, kind: (
                type(value) in (list, tuple)
                and len(value) <= kind.most
                and all(type(w) is str and w in kind.of for w in value)
            ),
        }[type(kind)](value, kind)
        if not ok:
            raise Refused(f"field {name} holds an undeclared value")
        encoded[name] = list(value) if isinstance(kind, Words) else value
    return encoded


@dataclass(frozen=True)
class Question:
    asks: str
    answers: dict[str, str]
    fields: tuple[str, ...]
    rule: Callable[[dict], str | None]
    label: str  # "proxy": what happened later. "reviewed": read by a reviewer.


HISTORY = (
    "stage",
    "failures",
    "failed_in_a_row",
    "same_failure_before",
    "input_changed_since_last",
    "minutes",
    "diagnostic_shown",
)


def rule_reliance(state):
    """Access and reliance differ: reading a log is not acting on it.

    Agents usually repair code without naming the failure, so a change made
    after the diagnostic was seen counts. Checked on a second set of reviewed
    cases, that finds most of the reliance which naming alone misses.
    """
    if state["diagnostic_shown"] is None:
        return None
    steps, seen = state["steps"] or (), state["diagnostic_shown"]
    if "cites" in steps or "edit_named" in steps:
        return "relied"
    for word in steps:
        if word == "evidence":
            seen = True
        elif word == "edit" and seen:
            return "relied"
    return "only_seen" if seen else "not_seen"


def rule_recurs(state):
    steps = state["steps"] or ()
    if not steps or not steps[-1].startswith("rerun"):
        return None
    if steps[-1] == "rerun_same" or state["same_failure_before"]:
        return "yes"
    return "no"


def rule_more(state):
    if state["diagnostic_shown"] is None:
        return None
    if not state["diagnostic_shown"] or state["stage"] == "test":
        return "yes"
    return "no"


def rule_returns(state):
    steps = state["steps"] or ()
    if state["minutes_since"] is None:
        return None
    if "edit_named" in steps or "cites" in steps:
        return "yes"
    return "yes" if state["minutes_since"] <= 30 else "no"


QUESTIONS = {
    "reliance": Question(
        "After a failed check returned, did the agent act on or explain its "
        "specific diagnostic? Steps are in order. Reading evidence alone is "
        "access, not reliance.",
        {
            "relied": "It cited the diagnostic's finding or changed what the diagnostic names",
            "only_seen": "The diagnostic was delivered or read, with no step resting on it",
            "not_seen": "No concrete diagnostic was delivered or read",
        },
        (*HISTORY, "steps"),
        rule_reliance,
        "reviewed",
    ),
    "recurs": Question(
        "The last step starts another attempt of the check that failed. Will "
        "that attempt fail again with one of the same failures?",
        {
            "yes": "At least one of the same tests or errors fails again",
            "no": "It passes, or fails only with different failures",
        },
        (*HISTORY, "steps"),
        rule_recurs,
        "proxy",
    ),
    "more_evidence": Question(
        "A failed check has just returned to an agent. Will the agent look up "
        "more evidence, such as the log or a diagnosis, before changing code "
        "or running a check?",
        {
            "yes": "The returned result is not enough to act on",
            "no": "The agent can act on the returned result",
        },
        HISTORY,
        rule_more,
        "proxy",
    ),
    "still_open": Question(
        "The conversation is being summarized while this failed check has no "
        "later passing attempt. Will the agent come back to this failure?",
        {
            "yes": "The work continues on this failure, so keep its evidence",
            "no": "The work has moved on, so the failure is stale",
        },
        (*HISTORY, "steps", "minutes_since", "checks_since"),
        rule_returns,
        "proxy",
    ),
}


def judgment(name, answer, by, confidence=None, reason=None):
    return {
        "question": name,
        "answer": answer,
        "abstained": answer is None,
        "confidence": confidence,
        "by": by,
        "reason": reason,
    }


def by_rule(name, state):
    question = QUESTIONS[name]
    answer = question.rule(encode(state, question.fields))
    return judgment(
        name, answer, "rule", reason="missing facts" if answer is None else None
    )


def request(name, state, model):
    question = QUESTIONS[name]
    return {
        "model": model,
        "state": encode(state, question.fields),
        "questions": {
            name: {
                "type": "choice",
                "instructions": question.asks,
                "criteria": question.answers,
            }
        },
    }


def read_reply(name, reply, least):
    """A model's answer, with anything unexpected turned into an abstention."""
    by = str(reply.get("model") or "model")[:80] if isinstance(reply, dict) else "model"
    try:
        answer = reply["answers"][name]
        choice, confidence = answer["choice"], float(answer["confidence"])
    except KeyError, TypeError, ValueError:
        return judgment(name, None, by, reason="no usable answer")
    if choice not in QUESTIONS[name].answers or not 0 <= confidence <= 1:
        return judgment(name, None, by, reason="no usable answer")
    if confidence < least:
        return judgment(name, None, by, confidence, "low confidence")
    return judgment(name, choice, by, confidence)


# Input tokens are bounded by the closed state. No decision model in the
# catalog costs more than this per call at that size.
CALL_CEILING_USD = 0.0005


STORE = """
CREATE TABLE IF NOT EXISTS judgments(
 run TEXT,question TEXT,answer TEXT,reason TEXT,judged REAL,PRIMARY KEY(run,question));
CREATE TABLE IF NOT EXISTS spending(
 id INTEGER PRIMARY KEY,at REAL,run TEXT,model TEXT,usd REAL);
"""


def store(state):
    path = state / "devloop/judgments.sqlite"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        path.touch(0o600)
    db = sqlite3.connect(path, timeout=5, check_same_thread=False)
    db.executescript(STORE)
    return db


class Budget:
    """A limit on everything spent here in 30 days, not on one command.

    A call is booked at its ceiling before it is sent and corrected after
    the provider states its cost. A crash therefore leaves the full booking.
    """

    def __init__(self, db, limit, run, model):
        self.db, self.limit, self.run, self.model = db, limit, run, model
        self.lock = threading.Lock()

    def total(self, run=None):
        return self.db.execute(
            "select coalesce(sum(usd),0) from spending where at>? and (? is null or run=?)",
            (time.time() - 30 * 86400, run, run),
        ).fetchone()[0]

    def reserve(self):
        with self.lock, self.db:
            self.db.execute("begin immediate")
            if self.total() + CALL_CEILING_USD > self.limit:
                return None
            return self.db.execute(
                "insert into spending(at,run,model,usd) values(?,?,?,?)",
                (time.time(), self.run, self.model, CALL_CEILING_USD),
            ).lastrowid

    def settle(self, booking, cost):
        if cost is None:
            return
        with self.lock, self.db:
            self.db.execute("update spending set usd=? where id=?", (cost, booking))


def send(body, run, client="sinnix-llm", timeout=30):
    """One metered request through the capturing client: status, reply, seconds."""
    started = time.monotonic()
    try:
        done = subprocess.run(
            [client, "--timeout", str(timeout), "--run", run, "router-decisions", "-"],
            input=json.dumps(body, allow_nan=False),
            capture_output=True,
            text=True,
            timeout=timeout + 10,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return type(error).__name__, None, time.monotonic() - started
    status = re.search(r"HTTP=(\d+)", done.stderr)
    try:
        reply = json.loads(done.stdout)
    except ValueError:
        reply = None
    return (
        int(status[1]) if status else "no response",
        reply if isinstance(reply, dict) else None,
        time.monotonic() - started,
    )


def by_model(name, state, budget, least=0.0, post=send, pause=5):
    """A model's judgment, the seconds it took and whether it took a retry."""
    model = budget.model
    body = request(name, state, model)
    for retried in (False, True):
        booking = budget.reserve()
        if booking is None:
            return judgment(name, None, model, reason="spending limit"), None, retried
        status, reply, seconds = post(body, budget.run)
        cost = None
        if reply and isinstance(reply.get("usage"), dict):
            cost = reply["usage"].get("cost")
        elif status == 429:
            cost = 0.0
        budget.settle(booking, cost if isinstance(cost, (int, float)) else None)
        if status != 429 or retried:
            break
        time.sleep(pause)
    if status != 200:
        said = judgment(name, None, model, reason=f"unavailable: {status}")
        return said, seconds, retried
    return read_reply(name, reply, least), seconds, retried


def interval(hits, total):
    """Wilson 95% bounds, which stay honest for the small counts seen here."""
    if not total:
        return None
    z, p = 1.96, hits / total
    middle = p + z * z / (2 * total)
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    scale = 1 + z * z / total
    return [
        round(max(0.0, (middle - spread) / scale), 3),
        round(min(1.0, (middle + spread) / scale), 3),
    ]


def score(pairs, answers):
    """Coverage, then error on the answered cases. pairs: (truth, answer)."""
    answered = [(t, a) for t, a in pairs if a is not None]
    right = sum(t == a for t, a in answered)
    by_answer = {}
    for word in answers:
        said = sum(a == word for _, a in answered)
        true = sum(t == word for t, _ in pairs)
        hit = sum(t == a == word for t, a in answered)
        by_answer[word] = {
            "true": true,
            "said": said,
            "precision": round(hit / said, 3) if said else None,
            "precision_95": interval(hit, said),
            # An abstention on a true case is a miss.
            "recall": round(hit / true, 3) if true else None,
            "recall_95": interval(hit, true),
        }
    recalls = [v["recall"] for v in by_answer.values() if v["recall"] is not None]
    return {
        "cases": len(pairs),
        "answered": len(answered),
        "accuracy": round(right / len(answered), 3) if answered else None,
        "balanced_accuracy": round(sum(recalls) / len(recalls), 3) if recalls else None,
        "answers": by_answer,
    }


OUTCOMES = {
    "recurs": ("episodes", "recurs"),
    "more_evidence": ("episodes", "asks"),
    "still_open": ("open_failures", "returns"),
}


def labelled(name, rows, reviewed=None):
    """(row, truth) with the outcome hidden from the state."""
    if name == "reliance":
        for row in rows["episodes"]:
            if truth := (reviewed or {}).get(row["run"]):
                yield row, truth
        return
    source, outcome = OUTCOMES[name]
    for row in rows[source]:
        truth = row["outcome"][outcome]
        if truth is None:
            continue
        steps = row["state"]["steps"]
        if name == "recurs" and not (steps and steps[-1].startswith("rerun")):
            continue
        yield row, "yes" if truth else "no"


def split(cases, held_out=0.4):
    """Earlier sessions to choose on, later ones to report. No session is in
    both, because one agent's habits would leak across."""
    first = {}
    for row, _ in cases:
        first.setdefault(row["session"], row["started"])
        first[row["session"]] = min(first[row["session"]], row["started"])
    order = sorted(first, key=first.get)
    counts = Counter(row["session"] for row, _ in cases)
    wanted, late = held_out * len(cases), set()
    for session in reversed(order):
        if wanted <= 0:
            break
        late.add(session)
        wanted -= counts[session]
    return (
        [c for c in cases if c[0]["session"] not in late],
        [c for c in cases if c[0]["session"] in late],
    )


def evaluate(cases, name, answer):
    pairs = [(truth, answer(row["state"])["answer"]) for row, truth in cases]
    return score(pairs, QUESTIONS[name].answers)


def always(name, cases):
    """The most common answer of the earlier cases, the floor to beat."""
    common = Counter(truth for _, truth in cases).most_common(1)
    word = common[0][0] if common else None
    return lambda state: judgment(name, word, "most common")


def usable(result, floor):
    """Whether a judgment beats its floor beyond chance on held-out cases."""
    if result["answered"] < 30 or floor["accuracy"] is None:
        return False
    bounds = interval(
        round(result["accuracy"] * result["answered"]), result["answered"]
    )
    return bounds is not None and bounds[0] > floor["accuracy"]


def collect(state, home, days, workers=4):
    with ProcessPoolExecutor(workers) as pool:
        return evidence.collect(state, home, time.time() - days * 86400, each=pool.map)


def ask_all(name, cases, budget, least):
    with ThreadPoolExecutor(3) as pool:
        replies = list(
            pool.map(lambda c: by_model(name, c[0]["state"], budget, least), cases)
        )
    seconds = sorted(s for _, s, _ in replies if s is not None)
    pairs = [
        (truth, said["answer"])
        for (_, truth), (said, _, _) in zip(cases, replies, strict=False)
    ]
    return score(pairs, QUESTIONS[name].answers) | {
        "median_seconds": round(seconds[len(seconds) // 2], 2) if seconds else None,
        "p90_seconds": round(seconds[len(seconds) * 9 // 10], 2) if seconds else None,
        "retried_after_429": sum(again for _, _, again in replies),
        "abstentions": Counter(
            said["reason"] for said, _, _ in replies if said["reason"]
        ),
    }


def measure(rows, reviewed, budgets=(), least=0.0, most=60):
    """Each judgment against its floor on later sessions, on equal cases."""
    report = {}
    for name, question in QUESTIONS.items():
        cases = list(labelled(name, rows, reviewed))
        # Rules were not fitted to the reviewed cases, so all of them count.
        early, late = (cases, cases) if question.label == "reviewed" else split(cases)
        held = {
            "most_common": evaluate(late, name, always(name, early)),
            "rule": evaluate(late, name, lambda state, n=name: by_rule(n, state)),
        }
        report[name] = entry = {
            "label": question.label,
            "earlier_cases": len(early),
            "held_out": held,
            "rule_beats_floor": usable(held["rule"], held["most_common"]),
        }
        if budgets and late:
            sample = late[:: max(1, math.ceil(len(late) / most))]
            entry["same_cases"] = {
                "most_common": evaluate(sample, name, always(name, early)),
                "rule": evaluate(sample, name, lambda state, n=name: by_rule(n, state)),
            } | {b.model: ask_all(name, sample, b, least) for b in budgets}
    return report


def one(state, home, session, run=None):
    """Judgments for the newest failed check of a session, or a named one."""
    since = time.time() - 14 * 86400
    rows, _ = evidence.collect(state, home, since, session=session)
    rows = [r for r in rows["episodes"] if run is None or r["run"] == run]
    if not rows:
        return None
    row = rows[-1]
    return {
        "run": row["run"],
        "facts": row["state"] | {"next_attempt": row["outcome"]["next_status"]},
        "inference": [
            by_rule(name, row["state"])
            for name in ("reliance", "recurs", "more_evidence")
        ],
    }


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def parser():
    p = Parser(
        prog="agentctl devloop judge", description=(__doc__ or "").split("\n", 1)[0]
    )
    verbs = p.add_subparsers(dest="verb", required=True)
    show = verbs.add_parser("session", help="the newest failed check of one session")
    show.add_argument("session", nargs="?", help="default: the calling session")
    show.add_argument("--run", help="a run ID from history, such as devkit:17")
    test = verbs.add_parser(
        "evaluate", help="error of each judgment on retained local sessions"
    )
    test.add_argument("--days", type=int, default=21)
    test.add_argument(
        "--reviewed", type=Path, help="JSON object of run ID to reliance label"
    )
    test.add_argument(
        "--save", type=Path, help="keep the extracted cases in this private file"
    )
    test.add_argument(
        "--cases", type=Path, help="use saved cases instead of reading transcripts"
    )
    test.add_argument(
        "--model",
        action="append",
        help="also ask this OpenRouter decision model (paid, repeatable)",
    )
    test.add_argument(
        "--max-usd",
        type=float,
        help="with --model: limit on all paid judgments of the last 30 days",
    )
    test.add_argument("--least-confidence", type=float, default=0.0)
    verbs.add_parser(
        "shadow",
        help="record local judgments for a finished turn (hook event on stdin)",
    )
    return p


def answer(argv, state, home):
    args = parser().parse_args(argv)
    if args.verb == "shadow":
        return [{"recorded": shadow(json.load(sys.stdin), state, home)}]
    if args.verb == "session":
        session = (
            args.session
            or os.environ.get("CLAUDE_CODE_SESSION_ID")
            or os.environ.get("CODEX_THREAD_ID")
        )
        if not session:
            raise ValueError("name a session ID, none is in the environment")
        if args.run and not RUN.fullmatch(args.run):
            raise ValueError("a run ID looks like devkit:17")
        found = one(state, home, session, args.run)
        return [found] if found else []
    if (args.model is None) != (args.max_usd is None):
        raise ValueError("--model and --max-usd go together")
    if args.max_usd is not None and not 0 < args.max_usd <= 1:
        raise ValueError("--max-usd must be above 0 and at most 1")
    reviewed = json.loads(args.reviewed.read_text()) if args.reviewed else None
    if args.cases:
        rows, coverage = json.loads(args.cases.read_text())
    else:
        rows, coverage = collect(state, home, args.days)
    if args.save:
        args.save.touch(0o600)
        args.save.write_text(json.dumps([rows, coverage]))
    if not args.model:
        report = measure(rows, reviewed)
        return [{"coverage": coverage, "questions": report}]
    with closing(store(state)) as db:
        run = f"devloop-judge-{time.strftime('%Y%m%dT%H%M%S')}"
        budgets = [
            Budget(db, args.max_usd, f"{run}-{n}", m) for n, m in enumerate(args.model)
        ]
        report = measure(rows, reviewed, budgets, args.least_confidence)
        paid = {
            "runs": {b.model: [b.run, round(b.total(b.run), 6)] for b in budgets},
            "usd_30_days": round(budgets[0].total(), 6),
        }
    return [{"coverage": coverage, "questions": report, "paid": paid}]


TAIL = 4 << 20


def shadow(event, state, home):
    """Record judgments of the checks a finished turn followed up.

    Runs beside a session, never in its way: at most TAIL bytes of the
    transcript named by the harness are read, and only when the index holds a
    failed check of this session that has none. Nothing is returned to the
    agent and nothing is sent.
    """
    session, path = event.get("session_id"), Path(str(event.get("transcript_path")))
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", str(session)):
        return 0
    index = state / "devloop/history.sqlite"
    if not index.is_file() or path.name != f"{session}.jsonl" or not path.is_file():
        return 0
    if home not in path.resolve().parents:
        return 0
    with (
        closing(evidence.readonly(index)) as runs_db,
        closing(evidence.readonly(state / "devkit/runs.db")) as devkit,
        closing(store(state)) as db,
    ):
        since = time.time() - 86400
        runs = evidence.attempts(runs_db, devkit, since, session)
        known = {row[0] for row in db.execute("select run from judgments")}
        # Once the next attempt has begun the steps are final. The index says
        # so, and each failure therefore costs at most one read.
        due = {
            run["id"]
            for number, run in enumerate(runs)
            if run["failures"]
            and run["id"] not in known
            and any(evidence.related(run, later) for later in runs[number + 1 :])
        }
        if not due:
            return 0
        found = evidence.read_session((0, [path], runs), tail=TAIL)["episodes"]
        states = {row["run"]: row["state"] for row in found if row["run"] in due}
        with db:
            for run in due:
                for name in ("reliance", "recurs", "more_evidence"):
                    said = (
                        by_rule(name, states[run])
                        if run in states
                        else judgment(name, None, "rule", reason="not in the tail read")
                    )
                    db.execute(
                        "insert or ignore into judgments values(?,?,?,?,?)",
                        (run, name, said["answer"], said["reason"], time.time()),
                    )
    return len(states)


def main(argv=None):
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    envelope = {"schema": SCHEMA, "ok": True}
    try:
        envelope["rows"] = answer(argv, state, Path.home())
    except (ValueError, OSError, sqlite3.Error) as error:
        envelope = {
            "schema": SCHEMA,
            "ok": False,
            "error": {"kind": type(error).__name__, "message": str(error)[:300]},
        }
    print(json.dumps(envelope, allow_nan=False))
    return 0 if envelope["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
