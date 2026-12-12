"""Native Sinex reads and Polylogue event admission."""

import asyncio
import base64
import os
import uuid
from datetime import UTC, datetime

from privacy import contains_credentials
from provider import decode, encode, safe_text


class OwnerError(ValueError):
    pass


async def owner_command(binary, *args, body=None):
    executable = os.environ.get(f"SINNIX_SHELL_AI_{binary.upper()}")
    if executable and not os.path.isabs(executable):
        raise OwnerError("Owner program must use its managed absolute path")
    if not executable and binary == "sinexctl":
        raise OwnerError("Scoped Sinex execution reader unavailable")
    executable = executable or binary
    process = await asyncio.create_subprocess_exec(
        executable, "--json", *args,
        stdin=asyncio.subprocess.PIPE if body is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(body), 2)
    except TimeoutError:
        raise OwnerError("Owner reply timed out") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode not in (0, 5) or len(output) > 64 * 1024:
        raise OwnerError("Owner interface unavailable")
    return decode(output)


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
        body = encode({
            "version": 1, **identity,
            "at": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "event": {"kind": kind, **fields},
        })
        if self.awaiting_ack:
            raise OwnerError("Earlier Polylogue event still requires acknowledgement")
        self.awaiting_ack = True
        for _ in range(2):
            try:
                result = await self.call("assistant-event", "--stdin", body=body)
                if result.get("outcome") != "ok":
                    raise OwnerError("Polylogue did not acknowledge an event")
                result = result["value"]
                session, input_id = result["session"], result["input"]
                position = result["position"]["inputs"]
                chain, event_id = result["chain"], result["event_id"]
                start, end, size = result["start"], result["end"], result["bytes"]
                if (
                    result.get("request") != identity
                    or not isinstance(session, str) or not session.startswith("session:shell-assistant:")
                    or (self.session_ref is not None and self.session_ref != session)
                    or not isinstance(input_id, str) or not input_id.startswith("shell-assistant:")
                    or type(chain) is not int or chain <= 0
                    or (self.source is not None and self.source != (input_id, chain))
                    or not isinstance(event_id, str) or not event_id
                    or type(start) is not int or type(end) is not int
                    or start < self.last_end or end <= start
                    or type(size) is not int or size != end - start
                    or type(position) is not int or position <= self.last_position
                    or type(result["duplicate"]) is not bool
                    or not isinstance(result["hash"], str) or not result["hash"]
                ):
                    raise OwnerError("Polylogue returned a mismatched receipt")
                self.session_ref = session
                self.source = input_id, chain
                self.last_end = end
                self.last_position = position
                self.sequence += 1
                self.awaiting_ack = False
                return
            except (OSError, ValueError, AttributeError, KeyError, TypeError):
                continue
        raise OwnerError("Polylogue event could not be acknowledged")


async def execution_context(execution, *, command=owner_command):
    if execution is None:
        return {"coverage": "no_execution"}, []
    include = os.environ.get("SINNIX_SHELL_AI_EXECUTION_CONTENTS") == "1"
    try:
        args = ("--include-contents",) if include else ()
        reply = await command("sinexctl", "execution", execution, *args)
        if reply.get("execution") != execution:
            raise OwnerError("Sinex evidence execution mismatch")
        position = reply["read_position"]
        if type(position) is not int or position <= 0:
            raise OwnerError("No pinned Sinex read position")

        cmd, output = reply["command"], reply["output"]
        status = cmd["state"]
        if status in {"unobserved", "excluded", "conflict", "incomplete", "unavailable"}:
            return {"coverage": "pending" if status == "unobserved" else status}, []
        if status != "reported" or not cmd.get("reference"):
            raise OwnerError("No referenced Sinex command observation")
        refs = []
        projected = {}
        for name, row in (("command", cmd), ("output", output)):
            states = {"reported", "complete", "empty", "partial", "unobserved", "unavailable", "conflict"}
            if row["state"] not in states:
                raise OwnerError("Unknown Sinex coverage")
            item = {"state": row["state"]}
            reference = row.get("reference")
            if reference:
                prefix = "sinex:ev/"
                if not reference.startswith(prefix) or str(uuid.UUID(reference[len(prefix):])) != reference[len(prefix):]:
                    raise OwnerError("Invalid Sinex reference")
                refs.append({"owner": "sinex", "reference": reference, "position": position})
                item["reference"] = reference
            text = row.get("text") if include and reference else None
            if text and safe_text(text, 3000) and not contains_credentials(text):
                item["text"] = text
                item["excerpt_truncated"] = row.get("excerpt_truncated") is True
            elif row["state"] in {"reported", "complete", "partial"}:
                item["contents"] = "withheld"
            projected[name] = item
        code = cmd.get("exit_code")
        if type(code) is int and 0 <= code <= 255:
            projected["command"]["exit_code"] = code
        return {"coverage": "available", **projected}, refs
    except (OSError, ValueError, TimeoutError, TypeError, KeyError, AttributeError):
        return {"coverage": "unavailable"}, []


async def compact_recall(cwd, *, call=call_polylogue):
    try:
        envelope = await call("brief", "--cwd", cwd, "--compact", "--budget", "512")
        if envelope.get("outcome") not in {"ok", "empty", "degraded"}:
            raise OwnerError("Polylogue brief could not be read")
        value = envelope["value"]["reply"]["steps"][0]["outcome"]["reply"]["reply"]
        coverage = value["coverage"]
        position = coverage["position"]
        refs = [
            {"owner": "polylogue", "reference": ref, "position": position}
            for ref in value["prepared"]["refs"][:8]
            if safe_text(ref, 500) and ref.startswith("session:")
        ]
        missing = bool(coverage.get("missing")) or bool(value["prepared"]["left_out"])
        return ("partial" if missing else "available") if refs else ("partial" if missing else "empty"), refs
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return "unavailable", []
