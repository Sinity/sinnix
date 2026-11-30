"""Guest-side loads and sensors for the memory-stall VM check.

hog NAME MIB RATE [--touch] [--io DIR GIB]
    Hold MIB MiB of anonymous memory, filled at RATE MiB/s (0: at once)
    with pages that compress about 3:1, like the host's zram measured.
    --touch rewrites every page continuously, so the memory stays hot.
    --io streams GIB GiB of files through DIR: writes a file, reads the
    previous one once, deletes the one before (a build's traffic, which
    never re-reads what the kernel has evicted).
    --reread DIR GIB writes GIB GiB of files once, then reads them all
    again in a loop: once they no longer fit in page cache every read is
    a refault, the thrash this host froze in.
push SWAP_FREE_PERCENT
    Grow hot memory until free swap falls to SWAP_FREE_PERCENT, then exit:
    whatever idle memory exists is pushed into swap and stays there.
observe OUT
    Sleep 50 ms in a loop and keep the longest gap between wakeups in OUT,
    standing in for the desktop's responsiveness.
sample OUT
    Every 200 ms append machine-wide memory pressure, MemAvailable and
    free swap to OUT as JSON lines.
summary SAMPLES SINCE UNTIL
    Print, as one JSON line, the first sample after SINCE in which every
    task was stalled on memory for more than 5% of the time, the lowest
    MemAvailable and free swap, and the highest full avg10 until UNTIL.
kills SINCE
    Print, as one JSON line, every kill any mechanism logged since SINCE.
"""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

PAGE = 4096
MIB = 1 << 20


def page_content() -> bytes:
    # A third random, the rest zeros: zstd keeps about a third.
    return os.urandom(PAGE // 3) + bytes(PAGE - PAGE // 3)


def fill_chunk() -> bytearray:
    return bytearray(b"".join(page_content() for _ in range(MIB // PAGE)))


def touch(chunks: list[bytearray]) -> None:
    for chunk in list(chunks):
        for offset in range(0, MIB, PAGE):
            chunk[offset] = (chunk[offset] + 1) & 0xFF


def io_loop(directory: str, gib: float) -> None:
    block = os.urandom(8 * MIB)
    per_file = 256 * MIB
    files = []
    n = 0
    while True:
        path = Path(directory) / f"io-{os.getpid()}-{n}"
        with open(path, "wb") as f:
            for _ in range(per_file // len(block)):
                f.write(block)
        files.append(path)
        if len(files) >= 2:
            with open(files[-2], "rb") as f:
                while f.read(8 * MIB):
                    pass
        while len(files) * per_file > gib * 1024 * MIB:
            files.pop(0).unlink()
        n += 1


def reread_loop(directory: str, gib: float) -> None:
    block = os.urandom(8 * MIB)
    paths = []
    for n in range(int(gib * 1024 / 64)):
        path = Path(directory) / f"reread-{os.getpid()}-{n}"
        with open(path, "wb") as f:
            for _ in range(8):
                f.write(block)
        paths.append(path)
    os.sync()
    while True:
        for path in paths:
            with open(path, "rb") as f:
                while f.read(8 * MIB):
                    pass


def meminfo() -> dict[str, int]:
    values = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, rest = line.split(":", 1)
        values[key] = int(rest.split()[0])
    return values


def main() -> None:
    mode, *args = sys.argv[1:]
    if mode == "hog":
        name, mib, rate = args[0], int(args[1]), float(args[2])
        hot = "--touch" in args
        for flag, target in (("--io", io_loop), ("--reread", reread_loop)):
            if flag in args:
                i = args.index(flag)
                threading.Thread(target=target, args=(args[i + 1], float(args[i + 2])), daemon=True).start()
        chunks: list[bytearray] = []
        started = time.monotonic()
        Path(f"/run/memory-stall/{name}.ready").write_text(str(os.getpid()))
        while True:
            want = mib if rate <= 0 else min(mib, int((time.monotonic() - started) * rate))
            while len(chunks) < want:
                chunks.append(fill_chunk())
            if hot:
                touch(chunks)
            else:
                time.sleep(0.5)
            if not hot and len(chunks) >= mib:
                time.sleep(3600)
    elif mode == "push":
        floor = float(args[0])
        chunks = []
        while True:
            info = meminfo()
            if info["SwapFree"] * 100 <= floor * info["SwapTotal"]:
                return
            for _ in range(16):
                chunks.append(fill_chunk())
            # Keep all of it hot, so the kernel swaps the idle memory instead.
            touch(chunks)
    elif mode == "observe":
        out = Path(args[0])
        worst = 0.0
        last = time.monotonic()
        while True:
            time.sleep(0.05)
            now = time.monotonic()
            gap = now - last - 0.05
            last = now
            if gap > worst:
                worst = gap
                out.write_text(json.dumps({"max_gap_s": worst}))
    elif mode == "sample":
        out = open(args[0], "a", buffering=1)
        while True:
            fields = {}
            for resource in ("memory", "io"):
                for line in Path(f"/proc/pressure/{resource}").read_text().splitlines():
                    kind, *pairs = line.split()
                    for pair in pairs:
                        key, value = pair.split("=")
                        fields[f"{resource}_{kind}_{key}"] = float(value)
            vmstat = dict(line.split() for line in Path("/proc/vmstat").read_text().splitlines())
            info = meminfo()
            out.write(json.dumps({
                "t": time.time(),
                "full_total_us": fields["memory_full_total"],
                "full_avg10": fields["memory_full_avg10"],
                "io_full_avg10": fields["io_full_avg10"],
                "refaults_file": int(vmstat["workingset_refault_file"]),
                "avail_mib": info["MemAvailable"] // 1024,
                "total_mib": info["MemTotal"] // 1024,
                "swap_free_mib": info["SwapFree"] // 1024,
                "swap_total_mib": info["SwapTotal"] // 1024,
            }) + "\n")
            time.sleep(0.2)
    elif mode == "summary":
        since, until = float(args[1]), float(args[2])
        rows = []
        with open(args[0]) as f:
            for line in f:
                row = json.loads(line)
                if since <= row["t"] <= until:
                    rows.append(row)
        stall = None
        for a, b in zip(rows, rows[1:]):
            if (b["full_total_us"] - a["full_total_us"]) / ((b["t"] - a["t"]) * 1e6) > 0.05:
                stall = b["t"]
                break
        rates = [
            (b["refaults_file"] - a["refaults_file"]) / (b["t"] - a["t"])
            for a, b in zip(rows[::5], rows[5::5])
        ]
        print(json.dumps({
            "first_stall": stall,
            "max_io_full_avg10": max((r["io_full_avg10"] for r in rows), default=None),
            "max_refaults_per_s": round(max(rates, default=0)),
            "min_avail_mib": min((r["avail_mib"] for r in rows), default=None),
            "min_swap_free_mib": min((r["swap_free_mib"] for r in rows), default=None),
            "max_full_avg10": max((r["full_avg10"] for r in rows), default=None),
        }))
    elif mode == "kills":
        out = subprocess.run(
            ["journalctl", "--since", f"@{float(args[0]):.3f}", "-o", "json", "--no-pager"],
            capture_output=True, text=True, check=True,
        ).stdout
        found = []
        for line in out.splitlines():
            entry = json.loads(line)
            message = entry.get("MESSAGE")
            if not isinstance(message, str):
                continue
            unit = entry.get("_SYSTEMD_UNIT", "")
            t = int(entry["__REALTIME_TIMESTAMP"]) / 1e6
            if unit == "memory-stall-killer.service" and message.startswith("killing "):
                found.append({"t": t, "by": "stall-killer", "what": message.split(":")[0][len("killing "):],
                              "why": message.split("; ", 1)[-1]})
            elif unit == "systemd-oomd.service" and message.startswith("Marked "):
                found.append({"t": t, "by": "oomd", "what": message.split()[1]})
            elif unit == "earlyoom.service" and message.startswith("sending SIG"):
                found.append({"t": t, "by": "earlyoom", "what": message.split(":")[0]})
            elif entry.get("_TRANSPORT") == "kernel" and ("Killed process" in message or "oom-kill:" in message):
                found.append({"t": t, "by": "kernel", "what": message[:200]})
        print(json.dumps(found))
    else:
        raise SystemExit(f"unknown mode {mode}")


if __name__ == "__main__":
    main()
