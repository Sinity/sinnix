import asyncio
import base64
import json
import sys
from types import SimpleNamespace

import httpx
import main
import privacy
import pytest
from main import EVIDENCE_CHANGED, Request, Shell
from owners import Journal, NoReply, OwnerError, compact_recall, execution_context
from provider import (
    MODEL,
    Attempt,
    Provider,
    ProviderError,
    encode,
    render_request,
    request_bytes,
)


@pytest.fixture(autouse=True)
def credential_environment(monkeypatch):
    environ = {}
    monkeypatch.setattr(privacy, "os", SimpleNamespace(environ=environ))
    return environ


def fixture_provider(handler):
    provider = Provider.__new__(Provider)
    provider.retry_after = 0
    provider.client = httpx.AsyncClient(
        base_url="http://fixture/v1/", transport=httpx.MockTransport(handler)
    )
    return provider


async def run_with_provider(handler, mode="propose"):
    provider = fixture_provider(handler)
    attempt = Attempt()
    try:
        fields = render_request(mode, "synthetic question", {}, [])
        answer = await provider.complete(
            fields, request_bytes(fields), attempt, lambda _: None, mode, set()
        )
        return answer, attempt
    finally:
        await provider.close()


def fixture_model(request, *, id="resp_fixture", status="completed", **overrides):
    if request.url.path.endswith("input_tokens"):
        fields = json.loads(request.content)
        assert fields["model"] == MODEL and fields["text"]["format"]["strict"]
        return httpx.Response(200, json={"input_tokens": 400})
    result = {
        "kind": "command",
        "command": "printf '%s\\n' fixture",
        "message": "Print fixture",
        "references": [],
    }
    result.update(overrides)
    final = {
        "id": id,
        "status": status,
        "model": MODEL,
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": json.dumps(result)}],
            }
        ],
    }
    created = {"type": "response.created", "response": {"id": "resp_fixture"}}
    terminal = {"type": f"response.{status}", "response": final}
    data = b"".join(
        b"data: " + encode(event) + b"\r\n\r\n" for event in (created, terminal)
    )
    return httpx.Response(200, content=data)


def test_complete_and_exact_archive_bytes():
    answer, attempt = asyncio.run(run_with_provider(fixture_model))
    assert answer["kind"] == "command"
    assert attempt.input_tokens == 400
    assert b'"response.completed"' in attempt.stream


@pytest.mark.parametrize(
    "override,status",
    [
        ({"id": None}, "invalid"),
        ({"id": "other"}, "invalid"),
        ({"status": "failed"}, "failed"),
        ({"status": "incomplete"}, "incomplete"),
        ({"command": None}, "invalid"),
        ({"command": "printf '\x1b'"}, "invalid"),
        ({"references": ["sinex:ev/other"]}, "invalid"),
    ],
)
def test_non_actionable_result(override, status):
    with pytest.raises(ProviderError) as error:
        asyncio.run(
            run_with_provider(lambda request: fixture_model(request, **override))
        )
    assert error.value.status == status


def test_over_budget_never_starts_inference():
    def count_only(request):
        assert request.url.path.endswith("input_tokens")
        return httpx.Response(200, json={"input_tokens": 5000})

    with pytest.raises(ProviderError, match="context exceeds"):
        asyncio.run(run_with_provider(count_only))


class Archive:
    def __init__(self):
        self.frames = []

    async def call(self, command, *, body):
        assert command == "assistant-event"
        frame = json.loads(body)
        self.frames.append(frame)
        sequence = frame["sequence"]
        return {
            "outcome": "ok",
            "value": {
                "session": f"session:shell-assistant:{frame['session']}",
                "input": f"shell-assistant:{frame['session']}",
                "chain": 1,
                "event_id": f"shell-assistant:{frame['attempt']}-{sequence}",
                "hash": "fixture",
                "start": 20 * (len(self.frames) - 1),
                "end": 20 * len(self.frames),
                "bytes": 20,
                "position": {"inputs": len(self.frames)},
                "duplicate": False,
                "request": {
                    key: frame[key]
                    for key in ("session", "turn", "attempt", "sequence")
                },
            },
        }


def test_shell_archives_before_offer_and_only_records_explicit_insertion():
    async def test():
        archive = Archive()
        output = []

        class Fixture:
            async def complete(
                self,
                fields,
                body,
                attempt,
                progress,
                mode,
                references,
                *,
                before_transfer,
            ):
                assert archive.frames[-1]["event"]["kind"] == "request"
                raw = base64.b64decode(archive.frames[-1]["event"]["raw_base64"])
                assert raw == body and json.loads(raw)["stream"]
                assert before_transfer is None
                return {
                    "kind": "command",
                    "command": "printf '%s\\n' fixture",
                    "message": "Print fixture",
                    "references": [],
                }

        def send(serial, kind, text):
            if kind == "command":
                assert archive.frames[-1]["event"]["status"] == "completed"
            output.append((serial, kind, text))

        shell = Shell(
            Fixture(), journal=lambda session: Journal(session, archive.call), send=send
        )
        await shell.request(Request("1:1:1", "propose", None, "/tmp", "print fixture"))
        turn = shell.turn
        await turn.task
        assert [row["event"]["kind"] for row in archive.frames] == [
            "request",
            "outcome",
        ]
        assert output[-1][1] == "command"
        await shell.accept(turn)
        assert archive.frames[-1]["event"]["kind"] == "outcome"
        await shell.authorize_insert(turn)
        assert output[-1][1] == "insert"
        await shell.accept(turn)
        await shell.accept(turn)
        assert [row["event"]["kind"] for row in archive.frames] == [
            "request",
            "outcome",
            "proposal_accepted",
        ]

    asyncio.run(test())


def test_cancelled_attempt_gets_terminal_receipt_and_new_request_remains_current():
    async def test():
        archive = Archive()
        active = asyncio.Event()
        output = []

        class Fixture:
            async def complete(
                self,
                fields,
                body,
                attempt,
                progress,
                mode,
                references,
                *,
                before_transfer,
            ):
                if not active.is_set():
                    active.set()
                    await asyncio.Future()
                return {
                    "kind": "answer",
                    "command": None,
                    "message": "New answer",
                    "references": [],
                }

        shell = Shell(
            Fixture(),
            journal=lambda session: Journal(session, archive.call),
            send=lambda *frame: output.append(frame),
        )
        await shell.request(Request("1:1:1", "propose", None, "/tmp", "previous"))
        await asyncio.wait_for(active.wait(), 1)
        await shell.request(Request("1:1:2", "ask", None, "/tmp", "next"))
        await shell.turn.task
        outcomes = [row for row in archive.frames if row["event"]["kind"] == "outcome"]
        assert [row["event"]["status"] for row in outcomes] == [
            "cancelled",
            "completed",
        ]
        assert len({row["attempt"] for row in outcomes}) == 2
        assert output[-1] == ("1:1:2", "answer", "New answer")

    asyncio.run(test())


def test_admission_retry_accepts_duplicate_receipt_for_identical_input():
    async def test():
        archive = Archive()
        request_bodies = []
        receipt = None

        async def lost_reply(*args, body):
            nonlocal receipt
            request_bodies.append(body)
            if receipt is None:
                receipt = await archive.call(*args, body=body)
                raise NoReply("lost acknowledgement")
            return {"outcome": "ok", "value": {**receipt["value"], "duplicate": True}}

        journal = Journal("fixture", lost_reply)
        await journal.append("request", prompt="synthetic prompt")
        first, retry = request_bodies
        assert first == retry
        assert journal.sequence == 1

    asyncio.run(test())


def test_secret_prefilter(credential_environment):
    credential_environment["SYNTHETIC_TOKEN"] = "fixture-secret-abcdefghijkl"
    fields = [
        "propose",
        "-",
        "L3RtcA==",
        base64.b64encode(b"print fixture-secret-abcdefghijkl").decode(),
    ]
    with pytest.raises(ValueError, match="credential-shaped"):
        Request.parse("1:1:1", fields)


EXECUTION = "01900000-0000-7000-8000-000000000001"
COMMAND_REF = "sinex:ev/01900000-0000-7000-8000-000000000002"
OUTPUT_REF = "sinex:ev/01900000-0000-7000-8000-000000000003"
REPLACEMENT_REF = "sinex:ev/01900000-0000-7000-8000-000000000004"


def execution_reply():
    return {
        "execution": EXECUTION,
        "read_position": 7,
        "source_state": None,
        "command": {
            "state": "reported",
            "exit_code": -9,
            "reference": COMMAND_REF,
            "origin": "unknown",
        },
        "output": {"state": "partial", "reference": OUTPUT_REF},
    }


def test_execution_projection_keeps_origin_and_withholds_excerpt_retention(monkeypatch):
    # The previous cloud excerpt opt-in has no independent retention authority.
    monkeypatch.setenv("SINNIX_SHELL_AI_EXECUTION_CONTENTS", "1")

    async def command(*args):
        assert args == ("sinexctl", "execution", EXECUTION)
        reply = execution_reply()
        reply["command"].update(text="synthetic command", cwd="/fixture")
        reply["output"].update(
            text="secret=SYNTHETIC_CREDENTIAL", excerpt_truncated=True
        )
        return reply

    observed = asyncio.run(execution_context(EXECUTION, command=command))
    assert observed.execution == EXECUTION
    assert observed.read_position == 7
    assert observed.command.origin == "unknown"
    assert observed.output.excerpt_truncated is True
    assert observed.references == (COMMAND_REF, OUTPUT_REF)
    assert observed.command.metadata() == {
        "state": "reported",
        "reference": COMMAND_REF,
        "exit_code": -9,
        "contents": "withheld",
    }
    assert observed.output.metadata() == {
        "state": "partial",
        "reference": OUTPUT_REF,
        "contents": "withheld",
    }


@pytest.mark.parametrize(
    "state,position",
    [
        ("unobserved", 0),
        ("excluded", 0),
        ("incomplete", 37),
        ("conflict", 37),
    ],
)
def test_negative_execution_coverage_keeps_its_cut_and_source_state(state, position):
    source = "excluded" if state == "excluded" else None

    async def command(*_):
        return {
            "execution": EXECUTION,
            "read_position": position,
            "source_state": source,
            "command": {"state": state},
            "output": {"state": state},
        }

    observed = asyncio.run(execution_context(EXECUTION, command=command))
    assert observed.read_position == position
    assert observed.references == ()
    assert observed.source_state == source
    assert observed.command.state == observed.output.state == state


@pytest.mark.parametrize(
    "section,field,value",
    [
        (None, "execution", "01900000-0000-7000-8000-000000000009"),
        (None, "read_position", 0),
        (None, "source_state", "excluded"),
        ("command", "reference", None),
        ("command", "origin", "human"),
        ("command", "state", "partial"),
        ("output", "state", "reported"),
        ("output", "reference", None),
        ("output", "reference", "sinex:ev/not-an-observation"),
        ("output", "reference", COMMAND_REF),
        ("output", "excerpt_truncated", "false"),
    ],
)
def test_malformed_execution_arms_fail_closed(section, field, value):
    async def command(*_):
        reply = execution_reply()
        (reply if section is None else reply[section])[field] = value
        return reply

    assert asyncio.run(execution_context(EXECUTION, command=command)) is None


@pytest.mark.parametrize("reply", ["sibling", "refused"])
def test_refused_or_foreign_receipt_is_final_for_the_attempt(reply):
    async def test():
        archive = Archive()
        calls = []

        async def owner(*args, body):
            calls.append(body)
            receipt = await archive.call(*args, body=body)
            if reply == "refused":
                return {"outcome": "refused", "value": {"reason": "synthetic"}}
            receipt["value"]["request"]["attempt"] = "other"
            return receipt

        journal = Journal("fixture", owner)
        with pytest.raises(
            OwnerError, match="refused" if reply == "refused" else "mismatched"
        ):
            await journal.append("request", prompt="synthetic prompt")
        # Only a lost reply is retried; the owner's answer is not re-decided.
        assert len(calls) == 1
        assert journal.sequence == 0
        with pytest.raises(OwnerError, match="requires acknowledgement"):
            await journal.append("outcome", status="failed")
        assert len(calls) == 1

    asyncio.run(test())


FAILURE_REPLY = {
    "outcome": "error",
    "error": {"kind": "refused", "message": "synthetic owner reason"},
}


def fake_owner(tmp_path, monkeypatch, behavior):
    """A managed Polylogue executable that records each invocation."""
    log = tmp_path / "calls"
    script = tmp_path / "polylogue"
    script.write_text(f"""#!{sys.executable}
import json, os, signal, sys, time
sys.stdin.buffer.read()
with open({str(log)!r}, "a") as log:
    log.write("call\\n")
behavior = {behavior!r}
if behavior == "crash":
    os.kill(os.getpid(), signal.SIGKILL)
if behavior == "hang":
    time.sleep(5)
if behavior == "garbage":
    sys.stdout.write("not json")
    sys.exit(0)
code, reply = behavior
sys.stdout.write(json.dumps(reply))
sys.exit(code)
""")
    script.chmod(0o755)
    monkeypatch.setenv("SINNIX_SHELL_AI_POLYLOGUE", str(script))
    return lambda: len(log.read_text().splitlines()) if log.exists() else 0


ANSWERED_EXITS = [
    (
        2,
        {
            "outcome": "error",
            "error": {"kind": "bad_value", "message": "synthetic owner reason"},
        },
        "bad_value",
    ),
    (3, FAILURE_REPLY, "refused"),
    (
        4,
        {
            "outcome": "error",
            "error": {"kind": "conflict", "message": "synthetic owner reason"},
        },
        "conflict",
    ),
    (
        5,
        {
            "outcome": "error",
            "error": {"kind": "stopped_early", "message": "synthetic owner reason"},
        },
        "stopped_early",
    ),
    (5, {"outcome": "degraded", "value": {}, "missing": ["synthetic"]}, "degraded"),
]


@pytest.mark.parametrize("code,reply,reason", ANSWERED_EXITS)
def test_owner_answer_through_the_executable_is_final(
    code, reply, reason, tmp_path, monkeypatch
):
    calls = fake_owner(tmp_path, monkeypatch, (code, reply))
    journal = Journal("fixture")
    with pytest.raises(OwnerError) as raised:
        asyncio.run(journal.append("request", prompt="synthetic prompt"))
    assert calls() == 1
    assert f"({reason})" in str(raised.value)
    assert "refused" not in str(raised.value) or code == 3
    if reply["outcome"] == "error":
        assert "synthetic owner reason" in str(raised.value)


@pytest.mark.parametrize(
    "behavior",
    [
        (6, {"outcome": "error", "error": {"kind": "not_running", "message": "x"}}),
        (7, {"outcome": "error", "error": {"kind": "timeout", "message": "x"}}),
        "crash",
        "garbage",
        "hang",
    ],
)
def test_owner_without_an_answer_is_retried_with_the_same_request(
    behavior, tmp_path, monkeypatch
):
    calls = fake_owner(tmp_path, monkeypatch, behavior)
    journal = Journal("fixture")
    with pytest.raises(OwnerError, match="could not be acknowledged"):
        asyncio.run(journal.append("request", prompt="synthetic prompt"))
    assert calls() == 2


def test_refused_admission_shows_the_owner_reason_and_never_dispatches(
    tmp_path, monkeypatch
):
    calls = fake_owner(tmp_path, monkeypatch, (3, FAILURE_REPLY))

    async def test():
        output = []

        class Fixture:
            async def complete(self, *args, **kwargs):
                raise AssertionError("dispatch without an accepted request")

        shell = Shell(Fixture(), send=lambda *frame: output.append(frame))
        await shell.request(Request("1:1:1", "ask", None, "/tmp", "synthetic"))
        await shell.turn.task
        return output

    output = asyncio.run(test())
    assert calls() == 1
    assert output[-1][1:] == (
        "error",
        "Polylogue did not accept the event (refused): synthetic owner reason",
    )


BRIEF_POSITION = {
    "index_instance": "fixture",
    "index": 7,
    "inputs": 3,
    "authored": 2,
    "queries": 1,
}
BRIEF_MISSING = [{"kind": "files_not_read", "count": 4, "at_least": True}]
BRIEF_LEFT_OUT = [{"item": "older sessions", "reason": "outside compact selection"}]


def brief_envelope(refs, missing, left_out):
    brief = {
        "coverage": {"position": BRIEF_POSITION, "missing": missing},
        "prepared": {
            "refs": refs,
            "left_out": left_out,
            "text": "synthetic brief body",
        },
    }
    step = {
        "verb": "brief",
        "outcome": {"status": "done", "reply": {"kind": "brief", "reply": brief}},
    }
    return {
        "outcome": "degraded",
        "value": {"kind": "steps", "reply": {"steps": [step]}},
    }


@pytest.mark.parametrize("missing_only", [False, True])
def test_compact_recall_carries_owner_cut_and_stays_local(monkeypatch, missing_only):
    refs = (
        []
        if missing_only
        else [f"session:codex:fixture-{i}" for i in range(9)]
        + [
            "session:codex:" + "long" * 150 + "\x1b[31m",
        ]
    )
    left_out = [] if missing_only else BRIEF_LEFT_OUT

    async def call(*args):
        assert args == ("brief", "--cwd", "/tmp", "--compact", "--budget", "512")
        return brief_envelope(refs, BRIEF_MISSING, left_out)

    async def recall(cwd):
        return await compact_recall(cwd, call=call)

    async def test():
        assert await recall("/tmp") == (
            "degraded",
            BRIEF_POSITION,
            refs,
            BRIEF_MISSING,
            left_out,
        )
        archive, output, views = Archive(), [], []

        async def overlay(text):
            views.append(text)
            return True

        monkeypatch.setattr(main, "compact_recall", recall)
        monkeypatch.setattr(main, "inspect", overlay)
        shell = Shell(
            object(),
            context=object(),
            journal=lambda session: Journal(session, archive.call),
            send=lambda *frame: output.append(frame),
        )
        await shell.request(Request("1:1:1", "recall", None, "/tmp", ""))
        await shell.turn.task
        assert output[-1][1] == "answer"
        assert f"degraded · {len(refs)} references" in output[-1][2]
        await shell.inspect(shell.turn)
        [view] = views
        assert view.count(json.dumps(BRIEF_POSITION)) == 1
        assert json.dumps(BRIEF_MISSING[0]) in view
        if refs:
            assert json.dumps(BRIEF_LEFT_OUT[0]) in view
            assert all(json.dumps(ref) in view for ref in refs)
        assert "\x1b" not in view and "synthetic brief body" not in view
        assert archive.frames == []

    asyncio.run(test())


def test_recall_distinguishes_unavailable_from_empty(monkeypatch):
    async def wrong_arm(*_):
        envelope = brief_envelope([], [], [])
        envelope["value"]["reply"]["steps"][0]["outcome"]["reply"]["kind"] = "read"
        return envelope

    async def recall(cwd):
        return await compact_recall(cwd, call=wrong_arm)

    async def test():
        monkeypatch.setattr(main, "compact_recall", recall)
        output = []
        shell = Shell(object(), send=lambda *frame: output.append(frame))
        await shell.request(Request("1:1:1", "recall", None, "/tmp", ""))
        await shell.turn.task
        assert (
            output[-1][2]
            == "Polylogue recall unavailable · scoped brief could not be read"
        )
        assert shell.turn.status == "incomplete"

    asyncio.run(test())


@pytest.mark.parametrize(
    "change,calls,outcome",
    [
        (None, ["count", "inference"], "completed"),
        ("admission", [], "failed"),
        ("lost_admission", [], None),
        ("count", ["count"], "failed"),
        ("inference", ["count", "inference"], "completed"),
        ("outcome_ack", ["count", "inference"], "completed"),
        ("inspect", ["count", "inference"], "completed"),
        ("insert", ["count", "inference"], "completed"),
        ("changed_origin", ["count"], "failed"),
        ("late_terminal", ["count"], "failed"),
        ("replacement", ["count"], "failed"),
        ("earlier_position", ["count"], "failed"),
    ],
)
def test_repair_rechecks_after_waits_before_transfer_and_editor_access(
    change, calls, outcome, monkeypatch
):
    async def test():
        archive = Archive()
        output, calls_made, views, admission_bodies = [], [], [], []
        reads = 0
        granted = True
        original = execution_reply()

        async def admit(*args, body):
            nonlocal granted
            kind = json.loads(body)["event"]["kind"]
            if kind == "request":
                admission_bodies.append(body)
            await asyncio.sleep(0)
            if kind == "request" and change == "lost_admission":
                raise NoReply("synthetic lost receipt")
            reply = await archive.call(*args, body=body)
            if (change, kind) in {("admission", "request"), ("outcome_ack", "outcome")}:
                granted = False
            return reply

        async def scoped_read(*args):
            nonlocal reads
            assert args == ("sinexctl", "execution", EXECUTION)
            reads += 1
            if not granted:
                raise OwnerError("synthetic grant withdrawn")
            reply = execution_reply()
            # Every successful check sees an unrelated head advance.
            reply["read_position"] = original["read_position"] + reads - 1
            if change == "late_terminal" and not calls_made:
                reply["output"] = {"state": "unobserved"}
            if "count" in calls_made:
                if change == "changed_origin":
                    reply["command"]["origin"] = "automation"
                if change == "replacement":
                    reply["output"]["reference"] = REPLACEMENT_REF
                if change == "earlier_position":
                    reply["read_position"] = 6
            return reply

        async def transport(request):
            nonlocal granted
            event = archive.frames[-1]["event"]
            assert event["kind"] == "request"
            archived = base64.b64decode(event["raw_base64"])
            count = request.url.path.endswith("/input_tokens")
            if count:
                count_body = json.loads(archived)
                for key in ("stream", "store", "max_output_tokens"):
                    del count_body[key]
                assert request.content == encode(count_body)
            else:
                assert request.content == archived
            evidence = json.loads(json.loads(request.content)["input"])["evidence"]
            assert evidence["command"]["reference"] == COMMAND_REF
            assert "origin" not in evidence["command"]
            refs = (
                [COMMAND_REF]
                if change == "late_terminal"
                else [COMMAND_REF, OUTPUT_REF]
            )
            assert event["evidence"] == [
                {
                    "owner": "sinex",
                    "reference": ref,
                    "position": original["read_position"],
                }
                for ref in refs
            ]
            assert evidence["output"]["state"] == (
                "unobserved" if change == "late_terminal" else "partial"
            )
            operation = "count" if count else "inference"
            calls_made.append(operation)
            await asyncio.sleep(0)
            if change == operation:
                granted = False
            return fixture_model(request, references=refs)

        async def overlay(text):
            views.append(text)
            return True

        monkeypatch.setattr(main, "inspect", overlay)
        provider = fixture_provider(transport)
        try:
            shell = Shell(
                provider,
                context=lambda execution: execution_context(
                    execution, command=scoped_read
                ),
                journal=lambda session: Journal(session, admit),
                send=lambda *frame: output.append(frame),
            )
            await shell.request(Request("1:1:1", "repair", EXECUTION, "/tmp", ""))
            await shell.turn.task
            assert calls_made == calls
            assert reads == (1 if outcome is None else len(calls) + 2)
            events = [row["event"] for row in archive.frames]
            if outcome is None:
                assert not events and len(admission_bodies) == 2
                assert admission_bodies[0] == admission_bodies[1]
                assert output[-1][1] == "error"
                return
            assert events[-1]["status"] == outcome
            assert any(event["kind"] == "chunk" for event in events) == (
                "inference" in calls
            )
            if outcome == "failed" or change in {"inference", "outcome_ack"}:
                assert output[-1][1:] == ("error", EVIDENCE_CHANGED)
                assert not any(kind == "command" for _, kind, _ in output)
                return

            assert output[-1][1] == "command"
            await shell.accept(shell.turn)
            assert archive.frames[-1]["event"]["kind"] == "outcome"
            if change == "inspect":
                granted = False
            await shell.inspect(shell.turn)
            assert len(views) == (0 if change == "inspect" else 1)
            if views:
                assert f"{EXECUTION} at position 7" in views[0]
                assert "Sinex command origin: unknown" in views[0]
                assert COMMAND_REF in views[0] and OUTPUT_REF in views[0]
            if change == "insert":
                granted = False
            await shell.authorize_insert(shell.turn)
            await shell.accept(shell.turn)
            if change:
                assert output[-1][1:] == ("withdraw", EVIDENCE_CHANGED)
                assert not shell.turn.inspection
                assert archive.frames[-1]["event"]["kind"] == "outcome"
            else:
                assert output[-2][1] == "insert"
                assert archive.frames[-1]["event"]["kind"] == "proposal_accepted"
                assert reads == 6
        finally:
            await provider.close()

    asyncio.run(test())


def test_managed_owner_program_wins_over_path(tmp_path, monkeypatch):
    import sys

    from owners import owner_command

    def fixture(path, value):
        path.write_text(
            f"#!{sys.executable}\nprint({json.dumps(json.dumps({'fixture': value}))})\n"
        )
        path.chmod(0o700)

    managed = tmp_path / "managed-polylogue"
    fixture(managed, "managed")
    fixture(tmp_path / "polylogue", "shadow")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("SINNIX_SHELL_AI_POLYLOGUE", str(managed))
    assert asyncio.run(owner_command("polylogue", "brief")) == {"fixture": "managed"}


def test_execution_read_has_no_ambient_http_fallback(tmp_path, monkeypatch):
    import sys

    marker = tmp_path / "started"
    executable = tmp_path / "sinexctl"
    executable.write_text(
        f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n"
    )
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("SINEX_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.delenv("SINNIX_SHELL_AI_SINEXCTL", raising=False)
    exact = "01900000-0000-7000-8000-000000000001"
    assert asyncio.run(execution_context(exact)) is None
    assert not marker.exists()


def test_cancel_queued_turn_while_previous_archive_receipt_is_pending():
    async def test():
        archive = Archive()
        recording = asyncio.Event()
        release = asyncio.Event()
        prompts = []
        output = []

        async def hold_previous_receipt(*args, body):
            if (
                json.loads(body)["event"]["kind"] == "outcome"
                and not recording.is_set()
            ):
                recording.set()
                await release.wait()
            return await archive.call(*args, body=body)

        class Fixture:
            async def complete(
                self,
                fields,
                body,
                attempt,
                progress,
                mode,
                references,
                *,
                before_transfer,
            ):
                prompts.append(archive.frames[-1]["event"]["prompt"])
                return {
                    "kind": "answer",
                    "command": None,
                    "message": "Answer",
                    "references": [],
                }

        shell = Shell(
            Fixture(),
            journal=lambda session: Journal(session, hold_previous_receipt),
            send=lambda *frame: output.append(frame),
        )
        await shell.request(Request("1:1:1", "ask", None, "/tmp", "previous"))
        await asyncio.wait_for(recording.wait(), 1)
        try:
            # The wire reader must be able to register and cancel both requests
            # even though neither may reach the provider before the receipt.
            await asyncio.wait_for(
                shell.request(Request("1:1:2", "ask", None, "/tmp", "superseded")), 0.5
            )
            await asyncio.wait_for(
                shell.request(Request("1:1:3", "ask", None, "/tmp", "cancelled")), 0.5
            )
            cancelled = shell.turn.task
            shell.cancel()
        finally:
            release.set()
        await cancelled
        await shell.request(Request("1:1:4", "ask", None, "/tmp", "latest"))
        await shell.turn.task

        events = [row["event"] for row in archive.frames]
        assert [event["kind"] for event in events] == [
            "request",
            "outcome",
            "request",
            "outcome",
        ]
        assert prompts == ["previous", "latest"]
        assert output[-1] == ("1:1:4", "answer", "Answer")
        assert not any(serial in {"1:1:2", "1:1:3"} for serial, _, _ in output)

    asyncio.run(test())
