import asyncio
import base64
import json

import httpx
import pytest

from main import Request, Shell
from owners import Journal, OwnerError
from provider import MODEL, Attempt, Provider, ProviderError, encode, render_request


async def run_with_provider(handler, mode="propose"):
    provider = Provider("fixture")
    await provider.client.aclose()
    provider.client = httpx.AsyncClient(
        base_url="https://fixture/v1/", transport=httpx.MockTransport(handler),
    )
    attempt = Attempt()
    try:
        answer = await provider.complete(
            render_request(mode, "synthetic question", {}, []), attempt, lambda _: None, mode, set(),
        )
        return answer, attempt
    finally:
        await provider.close()


def fixture_model(request, *, id="resp_fixture", status="completed", **overrides):
    if request.url.path.endswith("input_tokens"):
        fields = json.loads(request.content)
        assert fields["model"] == MODEL and fields["text"]["format"]["strict"]
        return httpx.Response(200, json={"input_tokens": 400})
    result = {"kind": "command", "command": "printf '%s\\n' fixture", "message": "Print fixture", "references": []}
    result.update(overrides)
    final = {
        "id": id, "status": status, "model": MODEL,
        "output": [{"type": "message", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": json.dumps(result)}]}],
    }
    created = {"type": "response.created", "response": {"id": "resp_fixture"}}
    terminal = {"type": f"response.{status}", "response": final}
    data = b"".join(b"data: " + encode(event) + b"\r\n\r\n" for event in (created, terminal))
    return httpx.Response(200, content=data)


def test_complete_and_exact_archive_bytes():
    answer, attempt = asyncio.run(run_with_provider(fixture_model))
    assert answer["kind"] == "command"
    assert attempt.input_tokens == 400
    assert b'"response.completed"' in attempt.stream


@pytest.mark.parametrize("override,status", [
    ({"id": None}, "invalid"), ({"id": "other"}, "invalid"),
    ({"status": "failed"}, "failed"), ({"status": "incomplete"}, "incomplete"),
    ({"command": None}, "invalid"), ({"command": "printf '\x1b'"}, "invalid"),
    ({"references": ["sinex:ev/other"]}, "invalid"),
])
def test_non_actionable_result(override, status):
    with pytest.raises(ProviderError) as error:
        asyncio.run(run_with_provider(lambda request: fixture_model(request, **override)))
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

    async def call(self, command, opt, body):
        assert (command, opt) == ("assistant-event", "--stdin")
        frame = json.loads(body)
        self.frames.append(frame)
        sequence = frame["sequence"]
        return {"outcome": "ok", "value": {
            "session": f"session:shell-assistant:{frame['session']}",
            "input": f"shell-assistant:{frame['session']}", "chain": 1,
            "event_id": f"shell-assistant:{frame['attempt']}-{sequence}", "hash": "fixture",
            "start": 20 * (len(self.frames) - 1), "end": 20 * len(self.frames), "bytes": 20,
            "position": {"inputs": len(self.frames)}, "duplicate": False,
            "request": {key: frame[key] for key in ("session", "turn", "attempt", "sequence")},
        }}


def test_shell_archives_before_offer_and_only_records_explicit_insertion():
    async def test():
        archive = Archive()
        output = []

        class Fixture:
            async def complete(self, fields, attempt, progress, mode, references):
                assert archive.frames[-1]["event"]["kind"] == "request"
                raw = base64.b64decode(archive.frames[-1]["event"]["raw_base64"])
                assert json.loads(raw)["stream"]
                return {"kind": "command", "command": "printf '%s\\n' fixture",
                        "message": "Print fixture", "references": []}

        def send(serial, kind, text):
            if kind == "command":
                assert archive.frames[-1]["event"]["status"] == "completed"
            output.append((serial, kind, text))

        shell = Shell(Fixture(), journal=lambda session: Journal(session, archive.call), send=send)
        await shell.request(Request("1:1:1", "propose", None, "/tmp", "print fixture"))
        turn = shell.turn
        await turn.task
        assert [row["event"]["kind"] for row in archive.frames] == ["request", "outcome"]
        assert output[-1][1] == "command"
        await shell.accept(turn)
        assert archive.frames[-1]["event"]["kind"] == "outcome"
        await shell.authorize_insert(turn)
        assert output[-1][1] == "insert"
        await shell.accept(turn)
        await shell.accept(turn)
        assert [row["event"]["kind"] for row in archive.frames] == ["request", "outcome", "proposal_accepted"]

    asyncio.run(test())


def test_cancelled_attempt_gets_terminal_receipt_and_new_request_remains_current():
    async def test():
        archive = Archive()
        active = asyncio.Event()
        output = []

        class Fixture:
            async def complete(self, fields, attempt, progress, mode, references):
                if not active.is_set():
                    active.set()
                    await asyncio.Future()
                return {"kind": "answer", "command": None, "message": "New answer", "references": []}

        shell = Shell(Fixture(), journal=lambda session: Journal(session, archive.call),
                      send=lambda *frame: output.append(frame))
        await shell.request(Request("1:1:1", "propose", None, "/tmp", "previous"))
        await asyncio.wait_for(active.wait(), 1)
        await shell.request(Request("1:1:2", "ask", None, "/tmp", "next"))
        await shell.turn.task
        outcomes = [row for row in archive.frames if row["event"]["kind"] == "outcome"]
        assert [row["event"]["status"] for row in outcomes] == ["cancelled", "completed"]
        assert len({row["attempt"] for row in outcomes}) == 2
        assert output[-1] == ("1:1:2", "answer", "New answer")

    asyncio.run(test())


def test_admission_retry_reuses_identical_input():
    async def test():
        archive = Archive()
        request_bodies = []

        async def lost_reply(*args, body):
            request_bodies.append(body)
            if len(request_bodies) == 1:
                raise OwnerError("lost acknowledgement")
            return await archive.call(*args, body=body)

        journal = Journal("fixture", lost_reply)
        await journal.append("request", prompt="synthetic prompt")
        assert request_bodies[0] == request_bodies[1]

    asyncio.run(test())


def test_secret_prefilter(monkeypatch):
    monkeypatch.setenv("SYNTHETIC_TOKEN", "fixture-secret-abcdefghijkl")
    fields = ["propose", "-", "L3RtcA==", base64.b64encode(b"print fixture-secret-abcdefghijkl").decode()]
    with pytest.raises(ValueError, match="credential-shaped"):
        Request.parse("1:1:1", fields)


def test_exact_execution_projection_withholds_ungranted_contents(monkeypatch):
    from owners import execution_context

    exact = "01900000-0000-7000-8000-000000000001"
    reference = "sinex:ev/01900000-0000-7000-8000-000000000002"
    monkeypatch.delenv("SINNIX_SHELL_AI_EXECUTION_CONTENTS", raising=False)

    async def command(binary, mode, execution, *options):
        assert (binary, mode, execution, options) == ("sinexctl", "execution", exact, ())
        return {
            "execution": exact, "read_position": 7,
            "command": {"state": "reported", "exit_code": 1, "reference": reference,
                        "text": "Contents erroneously returned without a grant"},
            "output": {"state": "partial", "text": "Output must stay local"},
        }

    evidence, refs = asyncio.run(execution_context(exact, command=command))
    assert evidence["command"] == {
        "state": "reported", "reference": reference, "exit_code": 1, "contents": "withheld",
    }
    assert evidence["output"] == {"state": "partial", "contents": "withheld"}
    assert refs == [{"owner": "sinex", "reference": reference, "position": 7}]


def test_wrong_execution_and_credential_output(monkeypatch):
    from owners import execution_context

    exact = "01900000-0000-7000-8000-000000000001"
    monkeypatch.setenv("SINNIX_SHELL_AI_EXECUTION_CONTENTS", "1")

    async def command(binary, mode, execution, *options):
        assert options == ("--include-contents",)
        return {
            "execution": exact, "read_position": 7,
            "command": {"state": "reported", "text": "false",
                        "reference": "sinex:ev/01900000-0000-7000-8000-000000000002"},
            "output": {"state": "complete", "text": "secret=SYNTHETIC_CREDENTIAL",
                       "reference": "sinex:ev/01900000-0000-7000-8000-000000000003"},
        }

    evidence, _ = asyncio.run(execution_context(exact, command=command))
    assert evidence["command"]["text"] == "false"
    assert evidence["output"]["state"] == "complete"
    assert evidence["output"]["contents"] == "withheld"
    assert "text" not in evidence["output"]
    sibling = "01900000-0000-7000-8000-000000000009"
    assert asyncio.run(execution_context(sibling, command=command)) == ({"coverage": "unavailable"}, [])


def test_reject_sibling_archive_receipt():
    async def test():
        archive = Archive()

        async def sibling(*args, body):
            receipt = await archive.call(*args, body=body)
            receipt["value"]["request"]["attempt"] = "other"
            return receipt

        journal = Journal("fixture", sibling)
        with pytest.raises(OwnerError, match="could not be acknowledged"):
            await journal.append("request", prompt="synthetic prompt")
        assert journal.sequence == 0

    asyncio.run(test())



def test_compact_recall_carries_owner_cut_and_stays_local():
    from owners import compact_recall

    async def call(*args):
        assert args == ("brief", "--cwd", "/tmp", "--compact", "--budget", "512")
        brief = {
            "coverage": {"position": {"inputs": 3}, "missing": [{"reason": "fixture gap"}]},
            "prepared": {"refs": ["session:codex:fixture"], "left_out": [], "text": "private source"},
        }
        return {
            "outcome": "ok", "value": {"reply": {"steps": [
                {"outcome": {"reply": {"reply": brief}}},
            ]}},
        }

    coverage, refs = asyncio.run(compact_recall("/tmp", call=call))
    assert coverage == "partial"
    assert refs == [{"owner": "polylogue", "reference": "session:codex:fixture", "position": {"inputs": 3}}]



@pytest.mark.parametrize("revoke_at", (None, "provider", "outcome_ack", "insert", "inspect"))
def test_repair_checks_current_grant_after_archiving_the_completed_result(revoke_at):
    async def test():
        archive = Archive()
        exact = "01900000-0000-7000-8000-000000000001"
        ref = "sinex:ev/01900000-0000-7000-8000-000000000002"
        output = []
        reads = 0
        granted = True

        async def admit(*args, body):
            nonlocal granted
            reply = await archive.call(*args, body=body)
            if revoke_at == "outcome_ack" and json.loads(body)["event"]["kind"] == "outcome":
                granted = False
            return reply

        async def context(execution):
            nonlocal reads
            assert execution == exact
            reads += 1
            if not granted:
                return {"coverage": "unavailable"}, []
            return {"coverage": "available", "output": {"state": "complete", "reference": ref}}, [
                {"owner": "sinex", "reference": ref, "position": 10},
            ]

        class Fixture:
            async def complete(self, fields, attempt, progress, mode, references):
                nonlocal granted
                assert mode == "propose" and references == {ref}
                assert json.loads(fields["input"])["evidence"]["output"]["reference"] == ref
                assert archive.frames[-1]["event"]["evidence"] == [
                    {"owner": "sinex", "reference": ref, "position": 10},
                ]
                if revoke_at == "provider":
                    granted = False
                return {"kind": "command", "command": "printf %s fixture",
                        "message": "Print fixture", "references": [ref]}

        shell = Shell(Fixture(), context=context, journal=lambda session: Journal(session, admit),
                      send=lambda *frame: output.append(frame))
        await shell.request(Request("1:1:1", "repair", exact, "/tmp", ""))
        await shell.turn.task
        assert reads == 2
        assert archive.frames[-1]["event"] == {
            "kind": "outcome", "status": "completed",
            "result": {"kind": "command", "command": "printf %s fixture"},
        }
        if revoke_at in {"provider", "outcome_ack"}:
            assert output[-1] == ("1:1:1", "error", "Execution evidence changed; request it again")
            assert not any(frame[1] == "command" for frame in output)
        else:
            assert output[-1] == ("1:1:1", "command", "printf %s fixture")
            if revoke_at == "insert":
                granted = False
                await shell.authorize_insert(shell.turn)
            elif revoke_at == "inspect":
                granted = False
                await shell.inspect(shell.turn)
            if revoke_at:
                assert output[-1] == ("1:1:1", "withdraw", "Execution evidence changed; request it again")
                assert not shell.turn.inspection
        await shell.accept(shell.turn)
        assert archive.frames[-1]["event"]["kind"] == "outcome"

    asyncio.run(test())


def test_managed_owner_program_wins_over_path(tmp_path, monkeypatch):
    import sys

    from owners import owner_command

    def fixture(path, value):
        path.write_text(f"#!{sys.executable}\nprint({json.dumps(json.dumps({'fixture': value}))})\n")
        path.chmod(0o700)

    managed = tmp_path / "managed-polylogue"
    fixture(managed, "managed")
    fixture(tmp_path / "polylogue", "shadow")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("SINNIX_SHELL_AI_POLYLOGUE", str(managed))
    assert asyncio.run(owner_command("polylogue", "brief")) == {"fixture": "managed"}



def test_execution_read_has_no_ambient_http_fallback(tmp_path, monkeypatch):
    import sys

    from owners import execution_context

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
    assert asyncio.run(execution_context(exact)) == ({"coverage": "unavailable"}, [])
    assert not marker.exists()
