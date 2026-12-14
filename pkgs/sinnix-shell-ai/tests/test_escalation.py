import asyncio
import json
from contextlib import asynccontextmanager
from uuid import UUID

import escalation
import pytest

SESSION = "11111111-1111-4111-8111-111111111111"
SIBLING = "22222222-2222-4222-8222-222222222222"
REQUEST = "Explain this synthetic pipeline"


@pytest.fixture
def claude_policy(monkeypatch):
    monkeypatch.setenv("SINNIX_SHELL_CLAUDE_CAPTURE_READY", "1")


class Wire:
    """A bounded scripted peer, with no native authentication or model access."""

    def __init__(self, respond, exit_status=0):
        self.stdin = self
        self.stdout = asyncio.StreamReader()
        self.respond = respond
        self.exit_status = exit_status
        self.closed = False

    def write(self, data):
        for record in self.respond(data):
            self.stdout.feed_data(json.dumps(record).encode() + b"\n")

    async def drain(self):
        pass

    def close(self):
        self.closed = True
        self.stdout.feed_eof()

    async def wait(self):
        return self.exit_status


def notification(method, **params):
    return {"method": method, "params": params}


def install_codex(monkeypatch, turn_messages, request_handler=None):
    seen = []

    def reply(line):
        row = json.loads(line)
        method = row.get("method")
        if method is None:
            assert row["id"] == "approval"
            assert "error" in row
            return []
        if method == "initialized":
            return []
        params = row["params"]
        seen.append((method, params))
        result = {}
        if method == "config/read":
            result = {
                "config": {
                    "mcp_servers": {"another": {"enabled": True}},
                    "features": dict.fromkeys(escalation.CODEX_DISABLED, False)
                    | {"multi_agent_v2": {"enabled": False}},
                    "web_search": "disabled",
                }
            }
        if method in {"thread/start", "thread/resume"}:
            assert params["config"] == {"mcp_servers.another.enabled": False}
            result = {
                "thread": {"id": SESSION, "environments": []},
                "sandbox": {"type": "readOnly", "networkAccess": False},
                "approvalPolicy": "never",
            }
        if method == "turn/start":
            assert params["threadId"] == SESSION
            assert params["environments"] == []
            assert params["sandboxPolicy"] == {
                "type": "readOnly",
                "networkAccess": False,
            }
            assert params["input"] == [{"type": "text", "text": REQUEST}]
            result = {"turn": {"id": "active"}}
            return [*turn_messages, {"id": row["id"], "result": result}]
        if request_handler:
            custom = request_handler(row)
            if custom is not None:
                return custom
        return [{"id": row["id"], "result": result}]

    @asynccontextmanager
    async def launch(args):
        assert args[:3] == ("codex", "app-server", "--stdio")
        assert ("--disable", "shell_tool") in tuple(zip(args, args[1:], strict=False))
        yield Wire(reply)

    monkeypatch.setattr(escalation, "launch", launch)
    return seen


def test_codex_resume_accepts_matching_final_result_only(monkeypatch):
    seen = install_codex(
        monkeypatch,
        [
            {
                "id": "approval",
                "method": "item/commandExecution/requestApproval",
                "params": {},
            },
            notification(
                "item/completed",
                threadId=SIBLING,
                turnId="active",
                item={
                    "type": "agentMessage",
                    "phase": "final_answer",
                    "text": "Wrong shell",
                },
            ),
            notification(
                "item/completed",
                threadId=SESSION,
                turnId="previous",
                item={
                    "type": "agentMessage",
                    "phase": "final_answer",
                    "text": "Previous turn",
                },
            ),
            notification(
                "item/completed",
                threadId=SESSION,
                turnId="active",
                item={
                    "type": "agentMessage",
                    "phase": "final_answer",
                    "text": "Correct answer",
                },
            ),
            notification(
                "turn/completed",
                threadId=SESSION,
                turn={"id": "active", "status": "completed"},
            ),
        ],
    )
    announced = []

    async def started(identity):
        announced.append(identity)

    assert asyncio.run(
        escalation.escalate("codex", REQUEST, "/", SESSION, started=started)
    ) == (
        SESSION,
        "Correct answer",
    )
    assert announced == [SESSION]
    assert dict(seen)["thread/resume"]["threadId"] == SESSION


def test_codex_failed_terminal_outcome_withholds_prior_final_text(monkeypatch):
    install_codex(
        monkeypatch,
        [
            notification(
                "item/completed",
                threadId=SESSION,
                turnId="active",
                item={
                    "type": "agentMessage",
                    "phase": "final_answer",
                    "text": "Incomplete answer",
                },
            ),
            notification(
                "turn/completed",
                threadId=SESSION,
                turn={"id": "active", "status": "failed"},
            ),
        ],
    )

    async def started(identity):
        assert identity == SESSION

    with pytest.raises(escalation.HarnessError, match="did not complete"):
        asyncio.run(escalation.escalate("codex", REQUEST, "/", None, started=started))


def test_codex_cancel_retries_interrupt_after_ack_race(monkeypatch):
    async def run():
        calls = []
        about_to_wait = asyncio.Event()

        def handler(row):
            if row["method"] != "turn/interrupt":
                return None
            assert row["params"] == {"threadId": SESSION, "turnId": "active"}
            calls.append(row["id"])
            if len(calls) == 1:
                return [
                    {
                        "id": row["id"],
                        "error": {"code": -32600, "message": "no active turn"},
                    }
                ]
            return [
                {"id": row["id"], "result": {}},
                notification(
                    "turn/completed",
                    threadId=SESSION,
                    turn={"id": "active", "status": "interrupted"},
                ),
            ]

        seen = install_codex(monkeypatch, [], handler)

        async def started(identity):
            assert identity == SESSION
            about_to_wait.set()

        task = asyncio.create_task(
            escalation.escalate("codex", REQUEST, "/", None, started=started)
        )
        await about_to_wait.wait()
        # Allow the fixture to acknowledge start before taking away the caller.
        await asyncio.sleep(0)
        assert "turn/start" in dict(seen)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(calls) == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "tools,is_error,exit_status,expected_error",
    [
        ([], False, 0, None),
        (["Bash"], False, 0, "policy"),
        ([], True, 1, "quota"),
        ([], False, 1, "did not complete"),
    ],
)
def test_claude_validates_init_result_and_exit(
    monkeypatch,
    claude_policy,
    tools,
    is_error,
    exit_status,
    expected_error,
):
    announced = []

    @asynccontextmanager
    async def launch(args, **kwargs):
        assert args[0] == "claude-shell-ai"
        assert args[-2] == "--session-id"
        identity = args[-1]
        assert str(UUID(identity)) == identity

        def reply(data):
            row = json.loads(data)
            if row["type"] == "control_request":
                assert row["request"]["subtype"] == "initialize"
                return [
                    {
                        "type": "control_response",
                        "response": {
                            "request_id": "initialize",
                            "subtype": "success",
                            "response": {"current_permission_mode": "dontAsk"},
                        },
                    }
                ]
            assert row["message"]["content"] == [{"type": "text", "text": REQUEST}]
            return [
                {
                    "type": "system",
                    "subtype": "init",
                    "session_id": identity,
                    "tools": tools,
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "session_id": identity,
                    "is_error": is_error,
                    "result": "Quota unavailable" if is_error else "Answer",
                },
            ]

        yield Wire(reply, exit_status)

    async def started(identity):
        announced.append(identity)

    monkeypatch.setattr(escalation, "launch", launch)
    request = escalation.escalate("claude", REQUEST, "/", None, started=started)
    if expected_error:
        with pytest.raises(escalation.HarnessError, match=expected_error):
            asyncio.run(request)
    else:
        identity, result = asyncio.run(request)
        assert announced == [identity]
        assert result == "Answer"


def test_claude_rejects_unscoped_startup_context_before_user_prompt(
    monkeypatch, claude_policy
):
    @asynccontextmanager
    async def launch(args, **kwargs):
        def reply(data):
            assert json.loads(data)["type"] == "control_request"
            return [
                {
                    "type": "system",
                    "subtype": "hook_response",
                    "output": "Private extra context",
                }
            ]

        yield Wire(reply)

    async def started(identity):
        pytest.fail("The session was not authorized to begin")

    monkeypatch.setattr(escalation, "launch", launch)
    with pytest.raises(escalation.HarnessError, match="unrelated context"):
        asyncio.run(escalation.escalate("claude", REQUEST, "/", None, started=started))


def test_claude_resume_and_cancel_use_the_native_session(monkeypatch, claude_policy):
    async def run():
        initialized = asyncio.Event()
        interrupted = []

        @asynccontextmanager
        async def launch(args, **kwargs):
            assert args[-2:] == ("--resume", SESSION)

            def reply(data):
                row = json.loads(data)
                if row.get("request_id") == "initialize":
                    return [
                        {
                            "type": "control_response",
                            "response": {
                                "request_id": "initialize",
                                "subtype": "success",
                                "response": {"current_permission_mode": "dontAsk"},
                            },
                        }
                    ]
                if row.get("request_id") == "interrupt":
                    assert row["request"]["subtype"] == "interrupt"
                    interrupted.append(True)
                    return [{"type": "result", "session_id": SESSION, "is_error": True}]
                assert row["type"] == "user" and row["session_id"] == SESSION
                return [
                    {
                        "type": "system",
                        "subtype": "init",
                        "session_id": SESSION,
                        "tools": [],
                    }
                ]

            yield Wire(reply)

        async def started(identity):
            assert identity == SESSION
            initialized.set()

        monkeypatch.setattr(escalation, "launch", launch)
        task = asyncio.create_task(
            escalation.escalate("claude", REQUEST, "/", SESSION, started=started)
        )
        await initialized.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert interrupted == [True]

    asyncio.run(run())


def test_claude_missing_capture_policy_refuses_before_launch(monkeypatch):
    monkeypatch.delenv("SINNIX_SHELL_CLAUDE_CAPTURE_READY", raising=False)

    async def claude_turn(*args, **kwargs):
        pytest.fail("Unqualified capture policy must stop before launching Claude")

    monkeypatch.setattr(escalation, "claude_turn", claude_turn)
    with pytest.raises(escalation.HarnessError, match="capture policy is unavailable"):
        asyncio.run(
            escalation.escalate("claude", REQUEST, "/", None, started=claude_turn)
        )
