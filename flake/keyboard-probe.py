#!/usr/bin/env python3
"""After an activation: letters and the emergency key pass through the remapper.

An active unit can still swallow letters, so this runs the installed keyboard job of
interception-tools (from its udevmon configuration) against a synthetic
keyboard, with scribe-tap writing to a scratch directory, reads the clone
exclusively (the compositor never sees these keys) and reports which key
presses and releases arrive. Exit 0 when all do or no remapper is installed.

usage: keyboard-probe.py   (as root)
"""

import fcntl
import os
import re
import select
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

EV_SYN, EV_KEY, EV_MSC = 0, 1, 4
FMT = "llHHi"
SIZE = struct.calcsize(FMT)


def ev(type_, code, value):
    now = time.time()
    return struct.pack(FMT, int(now), int((now % 1) * 1e6), type_, code, value)


def devices():
    return set(Path("/dev/input").glob("event*"))


def name_of(dev):
    return Path(f"/sys/class/input/{dev.name}/device/name").read_text().strip()


KEY_NAMES = {
    16: "Q",
    17: "W",
    18: "E",
    19: "R",
    20: "T",
    21: "Y",
    22: "U",
    23: "I",
    24: "O",
    25: "P",
    30: "A",
    31: "S",
    32: "D",
    33: "F",
    34: "G",
    35: "H",
    36: "J",
    37: "K",
    38: "L",
    44: "Z",
    45: "X",
    46: "C",
    47: "V",
    48: "B",
    49: "N",
    50: "M",
    40: "APOSTROPHE",
    67: "F9",
}


def keyboard_job():
    unit = subprocess.run(
        ["systemctl", "cat", "interception-tools.service"],
        capture_output=True,
        text=True,
    )
    match = re.search(r"/nix/store/[a-z0-9]+-udevmon\.yaml", unit.stdout)
    if not match:
        return None
    text = Path(match.group(0)).read_text()
    for block in text.split("- JOB:")[1:]:
        if "event-kbd" in block:
            return json_string(block)
    return None


def json_string(block):
    import json

    return json.loads(block.split("\n", 1)[0].strip())


def main():
    job = keyboard_job()
    if job is None:
        print("keyboard probe: no interception-tools keyboard job installed")
        return 0
    stages = [s.strip() for s in job.split("|")]
    uinput = stages[-1].split()[0]
    with tempfile.TemporaryDirectory() as tmp:
        tag = f"keyboard-probe-{os.getpid()}"
        stages = [
            re.sub(
                r"--data-dir \S+ --log-dir \S+",
                f"--data-dir {tmp} --log-dir {tmp}/logs",
                s,
            )
            for s in stages
        ]
        keys = ", ".join(f"KEY_{n}" for n in KEY_NAMES.values())
        spec_path = Path(tmp, "src.yaml")
        spec_path.write_text(
            f"NAME: {tag}\nEVENTS:\n  EV_SYN: [SYN_REPORT]\n  EV_KEY: [{keys}]\n  EV_MSC: [MSC_SCAN]\n"
        )
        before = devices()
        src = subprocess.Popen([uinput, "-c", str(spec_path)], stdin=subprocess.PIPE)
        new = []
        for _ in range(50):
            new = [d for d in devices() - before if name_of(d) == tag]
            if new:
                break
            time.sleep(0.1)
        if not new:
            print(
                "keyboard probe: FAILED: the synthetic keyboard did not appear",
                file=sys.stderr,
            )
            src.terminate()
            src.wait()
            return 6
        source = new[0]
        before = devices()
        pipeline = " | ".join(stages).replace("$DEVNODE", str(source))
        # Its own session, so stop_pipeline() reaches every pipeline stage, not only sh.
        job_process = subprocess.Popen(
            ["sh", "-c", pipeline], stderr=subprocess.DEVNULL, start_new_session=True
        )

        def stop_pipeline():
            # Stages write into tmp (--data-dir/--log-dir) until they exit, so
            # they must be gone before the directory is removed.
            try:
                os.killpg(job_process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            job_process.wait()
            src.terminate()
            src.wait()

        clones = []
        for _ in range(50):
            clones = [d for d in devices() - before if name_of(d) == tag]
            if clones:
                break
            time.sleep(0.1)
        if not clones:
            print("keyboard probe: FAILED: the remapper made no clone", file=sys.stderr)
            stop_pipeline()
            return 6
        reader = open(clones[0], "rb", buffering=0)
        fcntl.ioctl(reader, 0x40044590, 1)  # EVIOCGRAB: the compositor never sees these
        got, stop = [], threading.Event()

        def read_clone():
            while not stop.is_set():
                if not select.select([reader], [], [], 0.1)[0]:
                    continue
                data = reader.read(SIZE * 64)
                for i in range(0, len(data) - SIZE + 1, SIZE):
                    _, _, t, c, v = struct.unpack(FMT, data[i : i + SIZE])
                    if t == EV_KEY:
                        got.append((c, v))

        thread = threading.Thread(target=read_clone)
        thread.start()
        time.sleep(1.0)
        for code in KEY_NAMES:
            for value in (1, 0):
                src.stdin.write(
                    ev(EV_MSC, 4, 0x70042 if code == 67 else 0x70000 + code)
                    + ev(EV_KEY, code, value)
                    + ev(EV_SYN, 0, 0)
                )
                src.stdin.flush()
                time.sleep(0.06)
        time.sleep(1.0)
        stop.set()
        thread.join()
        reader.close()
        stop_pipeline()
    missing = [
        n for c, n in KEY_NAMES.items() if (c, 1) not in got or (c, 0) not in got
    ]
    if missing:
        print(
            f"keyboard probe: FAILED: these keys did not pass the remapper: {' '.join(missing)}",
            file=sys.stderr,
        )
        return 6
    print(f"keyboard probe: all {len(KEY_NAMES)} keys including F9 passed the remapper")
    return 0


sys.exit(main())
