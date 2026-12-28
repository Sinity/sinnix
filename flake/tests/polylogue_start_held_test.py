"""The notice about a start hold that a cutover left behind."""

import json
import os
import subprocess
import sys
import tempfile
import types
from importlib import util
from pathlib import Path

shown = []
desktop = True
notify = types.ModuleType("sinnix_lib.notify")
notify.notify_desktop = lambda title, body, **_: shown.append((title, body)) or desktop
sys.modules["sinnix_lib"] = types.ModuleType("sinnix_lib")
sys.modules["sinnix_lib.notify"] = notify
spec = util.spec_from_file_location("start_held", sys.argv[1])
unit = util.module_from_spec(spec)
spec.loader.exec_module(unit)

clock = 2_000_000_000.0
unit.time = types.SimpleNamespace(
    time=lambda: clock, strftime=unit.time.strftime, localtime=unit.time.localtime
)


def started(pid):
    return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19]


with tempfile.TemporaryDirectory() as directory:
    hold, state = Path(directory, "start-held"), Path(directory, "run/told")

    def write(content, age=0):
        text = content if isinstance(content, str) else json.dumps(content)
        hold.write_text(text)
        os.utime(hold, (clock - age, clock - age))
        state.unlink(missing_ok=True)

    def notices():
        shown.clear()
        before = hold.read_bytes() if hold.exists() else None
        code = unit.main(hold, state)
        assert (hold.read_bytes() if hold.exists() else None) == before
        return code, len(shown)

    assert notices() == (0, 0), "no hold, no notice"

    owner = subprocess.Popen(["sleep", "60"])
    mine = {"pid": owner.pid, "started": started(owner.pid)}
    mine |= {"plan": "/plan.json", "state": "switch.py /plan.json state"}
    write(mine, age=80 * 60)
    assert notices() == (0, 0), "the owner lives and it is not late"
    write(mine, age=91 * 60)
    assert notices() == (0, 1), "late"

    write(mine, age=60)
    assert notices() == (0, 0), "a new hold starts over"
    owner.kill()
    # Not reaped yet, so it is a zombie: that is not a living owner either.
    os.waitid(os.P_PID, owner.pid, os.WEXITED | os.WNOWAIT)
    assert notices() == (0, 1), "a dead owner is told at once"
    title, body = shown[0]
    assert title.startswith("Polylogue is off since ")
    assert str(hold) in body and "switch.py /plan.json state" in body, body
    owner.wait()
    clock += 59 * 60
    assert notices() == (0, 0), "not more than hourly"
    clock += 60
    assert notices() == (0, 1), "again after an hour"

    write({"pid": os.getpid(), "started": "1"})
    assert notices() == (0, 1), "the process ID now belongs to another process"

    for text in ("12:00 switch.py /plan.json", "", "[1]"):
        write(text, age=60)
        assert notices() == (0, 0), text
        write(text, age=91 * 60)
        assert notices() == (0, 1), text
    write("12:00 switch.py /plan.json", age=92 * 60)
    notices()
    assert "12:00 switch.py /plan.json" in shown[0][1]

    desktop = False
    write(mine)
    assert notices() == (1, 1), "without a desktop the unit fails"
    desktop = True
    assert notices() == (0, 1), "and tries again"
    hold.unlink()
    assert notices() == (0, 0) and not state.exists()
print("ok")
