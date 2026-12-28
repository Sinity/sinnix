"""Tell the desktop that a cutover left Polylogue switched off.

usage: start-held.py HOLD_FILE STATE_FILE

While HOLD_FILE exists the daemon does not start, and the program that wrote it
cannot report its own death. This says so once the program is gone or the file
is 90 minutes old, and again every hour. It removes and starts nothing.

HOLD_FILE holds a JSON object. Known keys, all optional: "pid" and "started"
(field 22 of /proc/PID/stat) of the owner, "plan", and "state", the command that
shows where the cutover stopped. Without a readable owner only the age counts.
"""

import json
import sys
import time
from pathlib import Path

from sinnix_lib.notify import notify_desktop

OLD = 90 * 60
AGAIN = 60 * 60


def alive(owner: dict) -> bool | None:
    """Whether the owner still runs, or None when the file does not tell."""
    pid = owner.get("pid")
    if not isinstance(pid, int):
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    fields = stat.rpartition(")")[2].split()
    if fields[0] == "Z":
        return False
    started = owner.get("started")
    # A process ID is given out again, also after a reboot.
    return started is None or str(started) == fields[19]


def main(hold: Path, state: Path) -> int:
    try:
        since = hold.stat().st_mtime
        text = hold.read_text(errors="replace")
    except FileNotFoundError:
        state.unlink(missing_ok=True)
        return 0
    try:
        owner = json.loads(text)
    except ValueError:
        owner = {}
    if not isinstance(owner, dict):
        owner = {}
    now = time.time()
    gone = alive(owner) is False
    if not gone and now - since < OLD:
        return 0
    # One file per hold: a new one gives its first notice at once.
    mark = f"{since}"
    try:
        told, at = state.read_text().split()
    except (OSError, ValueError):
        told, at = "", "0"
    if told == mark and 0 <= now - float(at) < AGAIN:
        return 0
    lines = [
        "The program that switched it off is gone."
        if gone
        else "The switch takes longer than planned.",
        f"Held by: {hold}",
    ]
    for key, label in (("plan", "Plan"), ("state", "Where it stands")):
        if isinstance(owner.get(key), str):
            lines.append(f"{label}: {owner[key]}")
    if not owner and text.strip():
        lines.append(f"The file says: {text.strip()[:200]}")
    title = time.strftime("Polylogue is off since %-d %b, %H:%M", time.localtime(since))
    print(title, *lines, sep="\n")
    if not notify_desktop(title, "\n".join(lines), urgency="critical"):
        # The unit fails, and the usual failure notice takes over.
        print("no desktop took the notice", file=sys.stderr)
        return 1
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(f"{mark} {now}")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
