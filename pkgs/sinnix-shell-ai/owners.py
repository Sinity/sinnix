"""Native Sinex reads and Polylogue event admission."""

import asyncio
import base64
import os
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from provider import decode, encode, safe_text


class OwnerError(ValueError):
    pass


class NoReply(OwnerError):
    """The owner may or may not have acted; only the identical request may follow."""


class OwnerAnswer(OwnerError):
    """The owner answered without accepting; its answer is final for the request."""

    @classmethod
    def of(cls, owner, reply):
        outcome = reply.get("outcome") if isinstance(reply, dict) else None
        error = reply.get("error") if isinstance(reply, dict) else None
        kind = error.get("kind") if isinstance(error, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        if outcome == "degraded":
            kind = "degraded"
        reason = (
            kind
            if isinstance(kind, str) and safe_text(kind, 64)
            else (
                outcome
                if isinstance(outcome, str) and safe_text(outcome, 32)
                else "unknown"
            )
        )
        if isinstance(message, str) and safe_text(message, 300):
            return cls(f"{owner} did not accept the event ({reason}): {message}")
        return cls(f"{owner} did not accept the event ({reason})")


# Exit statuses of the shared command surface. With --json, 0-5 carry the
# owner's full answer on stdout, which the caller interprets; 6 (not running) and 7 (timeout/cancelled)
# are reported by the client because no answer arrived.
ANSWERED = frozenset(range(6))


async def owner_command(binary, *args, body=None):
    executable = os.environ.get(f"SINNIX_SHELL_AI_{binary.upper()}")
    if executable and not os.path.isabs(executable):
        raise OwnerError("Owner program must use its managed absolute path")
    if not executable and binary == "sinexctl":
        raise OwnerError("Scoped Sinex execution reader unavailable")
    executable = executable or binary
    process = await asyncio.create_subprocess_exec(
        executable,
        "--json",
        *args,
        stdin=asyncio.subprocess.PIPE
        if body is not None
        else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(body), 2)
    except TimeoutError:
        raise NoReply("Owner reply timed out") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode not in ANSWERED or len(output) > 64 * 1024:
        raise NoReply("Owner interface unavailable")
    try:
        reply = decode(output)
    except ValueError:
        raise NoReply("Owner reply could not be read") from None
    return reply


async def call_polylogue(*args, body=None):
    return await owner_command("polylogue", *args, body=body)


def raw_bytes(data):
    return base64.b64encode(data).decode("ascii")


class Journal:
    def __init__(self, session, call=call_polylogue):
        self.session = session
        self.turn = str(uuid.uuid4())
        self.attempt = str(uuid.uuid4())
        self.sequence = 0
        self.session_ref = None
        self.call = call
        self.last_position = 0
        self.source = None
        self.last_end = 0
        self.awaiting_ack = False

    async def append(self, kind, **fields):
        identity = {
            "session": self.session,
            "turn": self.turn,
            "attempt": self.attempt,
            "sequence": self.sequence,
        }
        body = encode(
            {
                "version": 1,
                **identity,
                "at": datetime.now(UTC)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z"),
                "event": {"kind": kind, **fields},
            }
        )
        if self.awaiting_ack:
            raise OwnerError("Earlier Polylogue event still requires acknowledgement")
        self.awaiting_ack = True
        # Only a lost reply is retried, with the identical body, so the owner
        # resolves it from its receipt. A refusal or a receipt for another
        # subject is final for this attempt; the journal stays blocked.
        for _ in range(2):
            try:
                reply = await self.call("assistant-event", body=body)
            except (OSError, NoReply):
                continue
            break
        else:
            raise OwnerError("Polylogue event could not be acknowledged")
        if not isinstance(reply, dict) or reply.get("outcome") != "ok":
            raise OwnerAnswer.of("Polylogue", reply)
        try:
            result = reply["value"]
            session, input_id = result["session"], result["input"]
            position = result["position"]["inputs"]
            chain, event_id = result["chain"], result["event_id"]
            start, end, size = result["start"], result["end"], result["bytes"]
        except (ValueError, AttributeError, KeyError, TypeError):
            raise OwnerError("Polylogue did not acknowledge the event") from None
        if (
            result.get("request") != identity
            or not isinstance(session, str)
            or not session.startswith("session:shell-assistant:")
            or (self.session_ref is not None and self.session_ref != session)
            or not isinstance(input_id, str)
            or not input_id.startswith("shell-assistant:")
            or type(chain) is not int
            or chain <= 0
            or (self.source is not None and self.source != (input_id, chain))
            or not isinstance(event_id, str)
            or not event_id
            or type(start) is not int
            or type(end) is not int
            or start < self.last_end
            or end <= start
            or type(size) is not int
            or size != end - start
            or type(position) is not int
            or position <= self.last_position
            or type(result.get("duplicate")) is not bool
            or not isinstance(result.get("hash"), str)
            or not result["hash"]
        ):
            raise OwnerAnswer("Polylogue returned a mismatched receipt")
        self.session_ref = session
        self.source = input_id, chain
        self.last_end = end
        self.last_position = position
        self.sequence += 1
        self.awaiting_ack = False


@dataclass(frozen=True)
class Observation:
    state: str
    reference: str | None
    origin: str | None = None
    exit_code: int | None = None
    excerpt_truncated: bool | None = None

    def metadata(self):
        item = {"state": self.state}
        if self.reference is not None:
            item["reference"] = self.reference
        if self.exit_code is not None:
            item["exit_code"] = self.exit_code
        if self.state in {"reported", "complete", "partial"}:
            item["contents"] = "withheld"
        return item


@dataclass(frozen=True)
class Execution:
    execution: str
    # An unrelated advance of the owner head does not change the selected evidence.
    read_position: int = field(compare=False)
    source_state: str | None
    command: Observation
    output: Observation

    @property
    def references(self):
        return tuple(
            row.reference
            for row in (self.command, self.output)
            if row.reference is not None
        )

    @classmethod
    def parse(cls, execution, reply):
        position = reply["read_position"]
        source_state = reply["source_state"]
        if (
            reply["execution"] != execution
            or type(position) is not int
            or not 0 <= position < 2**63
        ):
            raise OwnerError("Invalid Sinex execution or read position")

        command, output = reply["command"], reply["output"]
        cmd_state, out_state = command["state"], output["state"]
        cmd_ref, out_ref = command.get("reference"), output.get("reference")
        if cmd_state != "reported":
            if (
                cmd_state not in {"unobserved", "excluded", "conflict", "incomplete"}
                or out_state != cmd_state
                or cmd_ref is not None
                or out_ref is not None
                or source_state != ("excluded" if cmd_state == "excluded" else None)
            ):
                raise OwnerError("Invalid Sinex execution coverage")
            return cls(
                execution,
                position,
                source_state,
                Observation(cmd_state, None),
                Observation(out_state, None),
            )

        observed_output = out_state in {"complete", "empty", "partial"}
        origin, code = command["origin"], command.get("exit_code")
        truncated = output.get("excerpt_truncated")
        if (
            position == 0
            or source_state is not None
            or cmd_ref is None
            or cmd_ref == out_ref
            or origin not in {"automation", "assisted", "unknown"}
            or (
                code is not None
                and (type(code) is not int or not -(2**63) <= code < 2**63)
            )
            or (
                truncated is not None
                and (type(truncated) is not bool or not observed_output)
            )
            or (observed_output and out_ref is None)
            or (out_state in {"unobserved", "conflict"} and out_ref is not None)
            or out_state
            not in {
                "complete",
                "empty",
                "partial",
                "unobserved",
                "unavailable",
                "conflict",
            }
        ):
            raise OwnerError("Invalid Sinex execution observations")
        for reference in (cmd_ref, out_ref):
            if reference is not None:
                event = reference.removeprefix("sinex:ev/")
                if reference == event or str(uuid.UUID(event)) != event:
                    raise OwnerError("Invalid Sinex event reference")
        return cls(
            execution,
            position,
            source_state,
            Observation(cmd_state, cmd_ref, origin, code),
            Observation(out_state, out_ref, excerpt_truncated=truncated),
        )


async def execution_context(execution, *, command=owner_command):
    if execution is None:
        return None
    try:
        # Only execution metadata is authorized for the request and its receipt.
        reply = await command("sinexctl", "execution", execution)
        return Execution.parse(execution, reply)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


async def compact_recall(cwd, *, call=call_polylogue):
    try:
        envelope = await call("brief", "--cwd", cwd, "--compact", "--budget", "512")
        status, line = envelope["outcome"], envelope["value"]
        if status not in {"ok", "empty", "degraded"} or line["kind"] != "steps":
            raise OwnerError("Polylogue brief could not be read")
        (step,) = line["reply"]["steps"]
        outcome = step["outcome"]
        if (
            step["verb"] != "brief"
            or outcome["status"] != "done"
            or outcome["reply"]["kind"] != "brief"
        ):
            raise OwnerError("Unexpected Polylogue brief reply")
        value = outcome["reply"]["reply"]
        coverage, prepared = value["coverage"], value["prepared"]
        position = coverage["position"]
        instance = position["index_instance"]
        refs, missing, left_out = (
            prepared["refs"],
            coverage.get("missing", []),
            prepared["left_out"],
        )
        if (
            not isinstance(instance, str)
            or not instance
            or any(c == ":" or c.isspace() for c in instance)
            or any(
                type(position[key]) is not int or not 0 <= position[key] < 2**63
                for key in ("index", "inputs", "authored", "queries")
            )
            or not isinstance(refs, list)
            or any(not isinstance(ref, str) or not ref for ref in refs)
            or not isinstance(missing, list)
            or any(not isinstance(item["kind"], str) for item in missing)
            or not isinstance(left_out, list)
            or any(
                not isinstance(item["item"], str) or not isinstance(item["reason"], str)
                for item in left_out
            )
        ):
            raise OwnerError("Invalid Polylogue brief coverage")
        return status, position, refs, missing, left_out
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
