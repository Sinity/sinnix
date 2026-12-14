"""Volatile shell session, cancellation and editor protocol."""

import asyncio
import base64
import binascii
import os
import re
import sys
import uuid
from dataclasses import dataclass
from json import dumps

from escalation import HarnessError, escalate
from overlay import inspect
from owners import (
    Execution,
    Journal,
    OwnerAnswer,
    OwnerError,
    compact_recall,
    execution_context,
    raw_bytes,
)
from privacy import contains_credentials
from provider import (
    Attempt,
    Provider,
    ProviderError,
    command_ok,
    encode,
    render_request,
    request_bytes,
    safe_text,
)

ID = re.compile(r"[0-9]{1,10}:[0-9]{1,10}:[0-9]{1,10}", re.ASCII)
MODES = {"propose", "ask", "diagnose", "repair", "recall", "codex", "claude"}
EVIDENCE_CHANGED = "Execution evidence changed. Request it again."


@dataclass(frozen=True)
class Request:
    id: str
    mode: str
    execution: str | None
    cwd: str
    text: str

    @classmethod
    def parse(cls, serial, fields):
        mode, execution, cwd, text = fields
        if mode not in MODES:
            raise ValueError("Unknown shell action")
        cwd, text = (
            base64.b64decode(value, validate=True).decode() for value in (cwd, text)
        )
        if not cwd.startswith("/") or not safe_text(cwd, 1536):
            raise ValueError("Invalid working directory")
        if (text or mode in {"propose", "codex", "claude"}) and not safe_text(
            text, 2200
        ):
            raise ValueError("Type a bounded shell request")
        if contains_credentials(text) or contains_credentials(cwd):
            raise ValueError("Request contains credential-shaped text")
        return cls(
            serial,
            mode,
            None if execution == "-" else str(uuid.UUID(execution)),
            cwd,
            text,
        )


@dataclass
class Turn:
    request: Request
    journal: Journal
    task: asyncio.Task | None = None
    action: asyncio.Task | None = None
    status: str | None = None
    inspection: str = ""
    invalidated: bool = False
    running: bool = False
    inserted: bool = False
    proposal: str | None = None
    insertion_authorized: bool = False
    evidence: Execution | None = None


def emit(serial, kind, text):
    print(f"{serial}\t{kind}\t{raw_bytes(text.encode())}", flush=True)


class Shell:
    def __init__(
        self, provider, *, journal=Journal, context=execution_context, send=emit
    ):
        self.session = str(uuid.uuid4())
        self.provider = provider
        self.turn = None
        self.journal = journal
        self.context = context
        self.send = send
        self.history = []
        self.native_sessions = {}

    def tell(self, turn, kind, text):
        if self.turn is turn and not turn.invalidated:
            self.send(turn.request.id, kind, text)

    def cancel(self):
        if self.turn and not self.turn.invalidated:
            self.turn.invalidated = True
            if self.turn.running and not self.turn.status:
                self.turn.task.cancel()
            if self.turn.action is not None:
                self.turn.action.cancel()

    async def request(self, request):
        previous = self.turn
        self.cancel()
        turn = Turn(request, self.journal(self.session))
        self.turn = turn
        turn.task = asyncio.create_task(self.run_after(previous, turn))

    async def run_after(self, previous, turn):
        # Keep receiving cancellations while the previous attempt settles.
        if previous is not None:
            await asyncio.gather(previous.task, return_exceptions=True)
        if not turn.invalidated:
            turn.running = True
            await self.run(turn)

    async def run(self, turn):
        request, journal = turn.request, turn.journal
        attempt = Attempt()
        native = None
        started = None
        result = None
        status = "failed"
        message = "Shell assistant unavailable"

        async def native_started(session):
            nonlocal native
            native = f"{request.mode}:{uuid.UUID(session)}"

        async def before_transfer():
            current = await self.evidence_is_current(turn)
            if turn.invalidated:
                raise asyncio.CancelledError
            if not current:
                raise ProviderError("failed", EVIDENCE_CHANGED)

        try:
            self.tell(turn, "status", "Preparing shell request")
            if request.mode == "recall":
                await self.recall(turn)
                return

            evidence = {"coverage": "not_requested"}
            refs = ()
            requires_execution = request.mode in {"diagnose", "repair"}
            if requires_execution:
                execution = await self.context(request.execution)
                if turn.invalidated:
                    return
                turn.evidence = execution
                if execution is None or execution.command.state != "reported":
                    if request.execution is None:
                        reason = "no execution was supplied"
                    elif execution is None:
                        reason = "scoped Sinex evidence is unavailable"
                    else:
                        reason = (
                            "pending"
                            if execution.command.state == "unobserved"
                            else execution.command.state
                        )
                    message = f"Exact execution evidence: {reason}"
                    turn.inspection = self.view(request.mode, message, execution)
                    turn.status = "incomplete"
                    self.tell(turn, "need_context", message)
                    return
                evidence = {
                    "coverage": "available",
                    "command": execution.command.metadata(),
                    "output": execution.output.metadata(),
                }
                refs = execution.references

            is_native = request.mode in {"codex", "claude"}
            prompt = (
                request.text
                or {
                    "ask": "Clarify the previous shell answer, or ask what help is needed.",
                    "diagnose": "Explain the failure of the supplied execution.",
                    "repair": "Propose a command addressing the evidenced cause, if enough information is available.",
                }[request.mode]
            )
            history = [row for cwd, row in self.history if cwd == request.cwd][-2:]
            while history and len(encode(history)) > 2048:
                history.pop(0)
            provider_mode = "propose" if request.mode == "repair" else request.mode
            fields = render_request(provider_mode, prompt, evidence, history)
            if is_native:
                provider, model = request.mode, "configured"
                native_prompt = encode(
                    {"request": prompt, "recent_shell_turns": history}
                ).decode()
                raw_request = native_prompt.encode()
            else:
                if not self.provider:
                    raise OwnerError("Configured OpenAI credential unavailable")
                provider, model = "openai", fields["model"]
                raw_request = request_bytes(fields)
            if contains_credentials(raw_request):
                raise OwnerError("Context contains credential-shaped text")

            # A cancelled request can race an admission. Shield the native
            # write, then settle the same attempt with its exact sequence.
            started = asyncio.create_task(
                journal.append(
                    "request",
                    prompt=prompt,
                    cwd=request.cwd,
                    provider=provider,
                    model=model,
                    raw_base64=raw_bytes(raw_request),
                    evidence=[
                        {
                            "owner": "sinex",
                            "reference": ref,
                            "position": turn.evidence.read_position,
                        }
                        for ref in refs
                    ],
                )
            )
            await asyncio.shield(started)

            if is_native:
                key = (request.mode, request.cwd)
                session, answer = await escalate(
                    request.mode,
                    native_prompt,
                    request.cwd,
                    self.native_sessions.get(key),
                    started=native_started,
                )
                if not safe_text(answer, 4500):
                    raise ProviderError(
                        "invalid", "Native answer exceeds the shell display limit"
                    )
                self.native_sessions[key] = session
                result = {
                    "kind": "answer",
                    "command": None,
                    "message": answer,
                    "references": [],
                }
            else:
                result = await self.provider.complete(
                    fields,
                    raw_request,
                    attempt,
                    lambda text: self.tell(turn, "progress", text),
                    provider_mode,
                    set(refs),
                    before_transfer=before_transfer if requires_execution else None,
                )
            if contains_credentials(result["message"]) or (
                result["command"] and contains_credentials(result["command"])
            ):
                raise ProviderError(
                    "invalid", "Model output contains credential-shaped text"
                )
            if result["kind"] == "command" and not await command_ok(result["command"]):
                raise ProviderError(
                    "invalid", "Model proposal did not pass Zsh syntax checking"
                )
            status = "completed"
        except asyncio.CancelledError:
            status, message = "cancelled", ""
        except ProviderError as error:
            status = {"refusal": "refused", "incomplete": "incomplete"}.get(
                error.status, "failed"
            )
            message = str(error)
        except (OwnerError, HarnessError) as error:
            message = str(error)
        except (OSError, ValueError, TypeError, AttributeError):
            pass

        # From here, cancel invalidates the editor without interrupting the
        # terminal event. No result is exposed before the archive receipts.
        turn.status = status
        try:
            if started is not None:
                await started
            if journal.sequence:
                await self.finish(journal, attempt, status, result, native)
        except OwnerAnswer as error:
            self.tell(turn, "error", str(error))
            return
        except (OSError, ValueError):
            self.tell(
                turn, "error", "Polylogue could not acknowledge this shell interaction"
            )
            return

        if status != "completed":
            if message:
                self.tell(turn, "error", message)
            return

        # Admission settles the attempt independently of whether its result is
        # eligible for the editor under the current grant.
        if not await self.check_disclosure(turn):
            return

        if result["kind"] == "command":
            turn.proposal = result["command"]
        text = turn.proposal or result["message"]
        turn.inspection = self.view(
            request.mode, result["message"], turn.evidence, text, journal.session_ref
        )
        # Follow-ups can reuse ordinary advice. Execution evidence is scoped
        # to an explicit diagnosis or repair and its own current grant.
        if not requires_execution:
            self.history.append(
                (request.cwd, {"request": prompt, "response": result["message"]})
            )
            self.history = self.history[-4:]
        self.tell(turn, result["kind"], text)

    async def finish(self, journal, attempt, status, result, native):
        # Streaming bytes are retained verbatim on completed, failed and
        # cancelled attempts. Credential-bearing bytes are withheld.
        if attempt.stream and not contains_credentials(attempt.stream):
            await journal.append("chunk", raw_base64=raw_bytes(attempt.stream))
        outcome = {"status": status}
        if attempt.reported_model:
            outcome["model"] = attempt.reported_model
        if isinstance(attempt.usage, dict):

            def tokens(value):
                return value if type(value) is int and value >= 0 else None

            input_total = tokens(attempt.usage.get("input_tokens"))
            output_total = tokens(attempt.usage.get("output_tokens"))
            cached = tokens(
                (attempt.usage.get("input_tokens_details") or {}).get("cached_tokens")
            )
            reasoning = tokens(
                (attempt.usage.get("output_tokens_details") or {}).get(
                    "reasoning_tokens"
                )
            )
            outcome["usage"] = {
                "input": input_total - cached
                if input_total is not None
                and cached is not None
                and cached <= input_total
                else None,
                "cached_input": cached,
                "output": output_total - reasoning
                if output_total is not None
                and reasoning is not None
                and reasoning <= output_total
                else None,
                "reasoning": reasoning,
            }
        if status == "completed":
            kind = result["kind"]
            outcome["result"] = {"kind": kind}
            if kind == "command":
                outcome["result"]["command"] = result["command"]
            else:
                outcome["result"]["text"] = result["message"]
        await journal.append("outcome", **outcome)
        if native:
            await journal.append("escalated", session=native)

    async def evidence_is_current(self, turn):
        if turn.invalidated:
            return False
        original = turn.evidence
        if original is None:
            return True
        current = await self.context(original.execution)
        return (
            not turn.invalidated
            and current is not None
            and current == original
            and current.read_position >= original.read_position
        )

    async def check_disclosure(self, turn, *, offered=False):
        if await self.evidence_is_current(turn):
            return True
        turn.proposal = None
        turn.inspection = ""
        turn.insertion_authorized = False
        self.tell(turn, "withdraw" if offered else "error", EVIDENCE_CHANGED)
        return False

    def start_action(self, turn, action):
        if turn.action is not None and not turn.action.done():
            if action == self.inspect:
                return
            turn.action.cancel()
        turn.action = asyncio.create_task(action(turn))

    async def authorize_insert(self, turn):
        if (
            turn.proposal
            and not turn.insertion_authorized
            and await self.check_disclosure(turn, offered=True)
        ):
            turn.insertion_authorized = True
            self.tell(turn, "insert", turn.proposal)

    async def inspect(self, turn):
        if turn.inspection and await self.check_disclosure(turn, offered=True):
            if not await inspect(turn.inspection):
                self.tell(turn, "status", "Kitty overlay unavailable")

    async def accept(self, turn):
        if turn.insertion_authorized and not turn.inserted and not turn.invalidated:
            turn.inserted = True
            try:
                await turn.journal.append("proposal_accepted")
                self.tell(turn, "status", "Inserted and recorded")
            except OwnerError:
                self.tell(
                    turn, "status", "Inserted; Polylogue acknowledgement unavailable"
                )

    async def recall(self, turn):
        recall = await compact_recall(turn.request.cwd)
        if turn.invalidated:
            return
        if recall is None:
            message = "Polylogue recall unavailable · scoped brief could not be read"
            details = []
        else:
            status, position, refs, missing, left_out = recall
            coverage = (
                "degraded"
                if status == "degraded" or missing or left_out
                else ("available" if refs else "empty")
            )
            message = f"Polylogue recall {coverage} · {len(refs)} references · Ctrl-X Ctrl-P inspects"
            details = [f"Polylogue position: {dumps(position)}"]
            details.extend(f"Reference: {dumps(ref)}" for ref in refs)
            details.extend(f"Missing: {dumps(item)}" for item in missing)
            details.extend(f"Left out: {dumps(item)}" for item in left_out)
        turn.inspection = (
            "\n\n".join(["Shell assistant / recall", message, *details]) + "\n"
        )
        turn.status = "incomplete" if recall is None else "completed"
        self.tell(turn, "answer", message)

    @staticmethod
    def view(mode, message, execution, text=None, archive=None):
        parts = [f"Shell assistant / {mode}", message]
        if text and text != message:
            parts.append(text)
        if execution is not None:
            parts.append(
                f"Sinex execution {execution.execution} at position {execution.read_position}"
            )
            if execution.source_state:
                parts.append(f"Sinex source: {execution.source_state}")
            parts.append(f"Sinex command: {execution.command.state}")
            if execution.command.origin:
                parts.append(f"Sinex command origin: {execution.command.origin}")
            parts.append(f"Sinex output: {execution.output.state}")
            if execution.output.excerpt_truncated:
                parts.append("Sinex marked the output excerpt as truncated")
            parts.extend(execution.references)
        if archive:
            parts.append(f"Polylogue: {dumps(archive)}")
        return "\n\n".join(parts) + "\n"


async def serve():
    os.umask(0o077)
    key = os.environ.get("OPENAI_API_KEY")
    shell = Shell(Provider(key) if key else None)
    reader = asyncio.StreamReader(limit=4096)
    await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader),
        sys.stdin.buffer,
    )
    try:
        while raw := await reader.readline():
            operation, serial, *fields = (
                raw.decode("ascii").removesuffix("\n").split("\t")
            )
            if not ID.fullmatch(serial):
                continue
            if operation == "request":
                try:
                    await shell.request(Request.parse(serial, fields))
                except (ValueError, binascii.Error) as error:
                    shell.send(serial, "error", str(error))
                continue
            turn = shell.turn
            if turn is None or turn.request.id != serial:
                continue
            if operation == "cancel":
                shell.cancel()
            if operation == "insert":
                shell.start_action(turn, shell.authorize_insert)
            if operation == "accept":
                await shell.accept(turn)
            if operation == "inspect":
                shell.start_action(turn, shell.inspect)
    except (ValueError, BrokenPipeError):
        pass
    finally:
        shell.cancel()
        if shell.turn:
            try:
                await asyncio.gather(
                    *(
                        task
                        for task in (shell.turn.task, shell.turn.action)
                        if task is not None
                    ),
                    return_exceptions=True,
                )
            except (asyncio.CancelledError, BrokenPipeError):
                pass
        if shell.provider:
            await shell.provider.close()


if __name__ == "__main__":
    asyncio.run(serve())
