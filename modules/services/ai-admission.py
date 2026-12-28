"""Wait until one AI backend may hold an exclusive resource, then exit.

Usage: ai-admission.py RESOURCE SELF PEER=BACKEND_UNIT...

Runs as the oneshot NAME-admission.service that its backend requires. The unit
stays active for as long as the backend needs it, and that active state is the
lease. A peer that serves nobody is stopped. A peer with an open connection (a
request in flight, or a pin) and a running `sinnix ai batch` job are waited
for, so the client's own timeout decides how long it queues.
"""

import fcntl
import subprocess
import sys
import time
from pathlib import Path

RUN = Path("/run/sinnix-ai")
CONNECTED = "03"


def state(unit):
    return subprocess.run(
        ["systemctl", "show", "--property=ActiveState", "--value", unit],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def connections(name, table="/proc/net/unix"):
    """Clients connected to a proxy, including one it has not accepted yet."""
    path = str(RUN / f"{name}-proxy.sock")
    rows = (line.split() for line in Path(table).read_text().splitlines()[1:])
    return sum(len(row) == 8 and row[7] == path and row[5] == CONNECTED for row in rows)


def admit(resource, name, peers):
    """Take the lease now, or return who has it."""
    with (RUN / f"{resource}.batch").open() as batch:
        try:
            fcntl.flock(batch, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "a batch job"
        # The batch lock stays held until the holder is written: a batch that
        # starts afterwards sees this unit and waits for it.
        record = RUN / f"{resource}.holder"
        holder = record.read_text().strip() if record.exists() else ""
        if holder in peers and state(f"{holder}-admission.service") in (
            "active",
            "activating",
        ):
            if connections(holder):
                return holder
            print(f"stopping idle {holder}", flush=True)
            subprocess.run(
                ["systemctl", "stop", f"{holder}-proxy.service", peers[holder]],
                check=True,
            )
        record.write_text(name)
        return None


def main(resource, name, *pairs):
    peers = dict(pair.split("=", 1) for pair in pairs)
    waiting = None
    # An earlier lease of this backend is over. Left on record, it would make
    # a batch job wait for a service that is itself waiting for the batch.
    with (RUN / f"{resource}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = RUN / f"{resource}.holder"
        if record.exists() and record.read_text().strip() == name:
            record.write_text("")
    while True:
        with (RUN / f"{resource}.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            held_by = admit(resource, name, peers)
        if held_by is None:
            return
        if held_by != waiting:
            print(f"{name} waits for {held_by}", flush=True)
            waiting = held_by
        time.sleep(1)


if __name__ == "__main__":
    main(*sys.argv[1:])
