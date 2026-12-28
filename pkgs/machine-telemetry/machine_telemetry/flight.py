"""Flight recorder: what the machine did in the seconds around memory pressure.

A cheap one-second tick keeps the last half minute in memory. When memory
stalls, runs out, a process is killed or the desktop stops answering, that
half minute is written, followed by detailed samples until the machine has
recovered. Rows are synced to disk every few seconds by a writer of their
own, so they survive a forced reboot. Nothing here changes any limit.
"""

from __future__ import annotations

import json
import os
import queue
import socket
import sqlite3
import struct
import sys
import threading
import time
from collections import Counter, deque
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sinnix_lib.values import read_text

from . import collector, segments, store

CGROUPS = Path("/sys/fs/cgroup")
SHM = Path("/dev/shm")
MIB = 1024**2

TICK = 1.0
BEFORE = 30  # ticks kept in memory
IDLE_SCAN = 15.0  # seconds between cgroup scans while nothing is wrong
CALM = 30.0  # seconds without a reason that end an incident
FAST = 60.0  # seconds of one-second samples after each new reason
SLOW_TICK = 5.0
SHM_PERIOD = 30.0
COMMIT_EVERY = 2.0

# Share of a five-tick window in which no task could run for want of memory.
# Ordinary builds pass 10 % many times a day; 30 % was rare (2026-12).
STALLED = 30.0
SEVERE = 50.0
UNANSWERED_MS = 1000.0

MAX_GROUPS = 2048
LARGEST = 8
GROWING = 6
GONE_BYTES = 256 * MIB
# Stored JSON. The upper part of a day's budget is kept for severe incidents.
INCIDENT_BYTES = 2 * MIB
DAY_BYTES = 16 * MIB
SEVERE_DAY_BYTES = 24 * MIB

VMSTAT = (
    "pgscan_direct",
    "pgsteal_direct",
    "pgscan_kswapd",
    "pgsteal_kswapd",
    "pswpin",
    "pswpout",
    "workingset_refault_anon",
    "workingset_refault_file",
    "oom_kill",
)
MEMINFO = {
    "MemAvailable": "avail_mib",
    "MemFree": "free_mib",
    "Active(file)": "active_file_mib",
    "Inactive(file)": "inactive_file_mib",
    "AnonPages": "anon_mib",
    "Cached": "cached_mib",
    "Shmem": "shmem_mib",
    "SwapFree": "swap_free_mib",
}


def stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def numbers(text: str | None) -> dict[str, int]:
    """`key value` and `key: value kB` lines."""
    found = {}
    for line in (text or "").splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1].isdigit():
            found[fields[0].rstrip(":")] = int(fields[1])
    return found


def stalls(directory: Path, suffix: str = "") -> dict[str, float]:
    """Cumulative stall time in microseconds, e.g. `memory_full`."""
    found = {}
    for resource in ("cpu", "io", "memory"):
        for key, value in collector.parse_psi(
            str(directory / (resource + suffix))
        ).items():
            if key.endswith("_total"):
                found[f"{resource}_{key.removesuffix('_total')}"] = value
    return found


def host_state() -> dict:
    memory = numbers(read_text("/proc/meminfo"))
    vm = numbers(read_text("/proc/vmstat"))
    try:
        shm = os.statvfs(SHM)
        shm_mib = (shm.f_blocks - shm.f_bfree) * shm.f_frsize // MIB
    except OSError:
        shm_mib = None
    return {
        "psi": stalls(Path("/proc/pressure")),
        "vm": {key: vm[key] for key in VMSTAT if key in vm}
        | {"allocstall": sum(v for k, v in vm.items() if k.startswith("allocstall"))},
        "gauges": {
            name: memory[key] // 1024 for key, name in MEMINFO.items() if key in memory
        }
        | {"dev_shm_mib": shm_mib}
        | collector.zram_metrics(),
        "total_mib": memory.get("MemTotal", 0) // 1024,
        "swap_total_mib": memory.get("SwapTotal", 0) // 1024,
    }


def efficiency(counts: dict[str, int | None]) -> float | None:
    """Pages reclaimed per page a stalled allocation scanned. None: no scan."""
    scanned, taken = counts.get("pgscan_direct"), counts.get("pgsteal_direct")
    return round(taken / scanned, 3) if scanned and taken is not None else None


def difference(before: dict, after: dict) -> dict[str, int]:
    """Counter growth. A missing or reset counter has none, which is not zero."""
    return {
        key: int(value - before[key])
        for key, value in after.items()
        if key in before and value >= before[key]
    }


def host_change(before: dict, after: dict, seconds: float) -> dict:
    vm = difference(before["vm"], after["vm"])
    return {
        "seconds": round(seconds, 3),
        "stall_pct": {
            key: round(value / seconds / 1e4, 1)
            for key, value in difference(before["psi"], after["psi"]).items()
        },
        "vm": {key: value for key, value in vm.items() if value},
        "direct_efficiency": efficiency(vm),
        **{
            name: round(vm[key] * os.sysconf("SC_PAGE_SIZE") / MIB / seconds, 1)
            for key, name in (("pswpin", "in_mib_s"), ("pswpout", "out_mib_s"))
            if key in vm
        },
        **after["gauges"],
    }


def scan(root: Path) -> tuple[dict[str, dict], bool]:
    """Every cgroup that accounts memory; `leaf` ones do not contain another."""
    groups: dict[str, dict] = {}
    for directory, _, files in os.walk(root):
        if "memory.current" not in files:
            continue
        if len(groups) == MAX_GROUPS:
            return groups, True
        path = Path(directory)
        try:
            inode = path.stat().st_ino
            current = int((path / "memory.current").read_text())
            swap = int(read_text(path / "memory.swap.current") or 0)
        except (OSError, ValueError):
            continue  # it ended while it was read
        name = str(path.relative_to(root))
        groups[name] = {
            "inode": inode,
            "bytes": current + swap,
            "current": current,
            "swap": swap,
            "events": numbers(read_text(path / "memory.events.local")),
            "leaf": True,
            "parent": str(path.parent.relative_to(root)),
        }
        parent = groups.get(groups[name]["parent"])
        if parent and parent["leaf"]:
            parent["leaf"] = False
            parent["subtree"] = numbers(read_text(path.parent / "memory.events"))
    return groups, False


def unseen_kills(before: dict[str, dict], after: dict[str, dict]) -> dict[str, int]:
    """Kills in groups that came and went between two scans, by parent.

    A parent's subtree count outlives its children. What the children that
    are still there do not explain belongs to one that has ended.
    """
    kills = {}
    for name, group in after.items():
        old = before.get(name)
        counted = "events" if group["leaf"] else "subtree"
        if old and old["inode"] == group["inode"]:
            if counted not in old:
                continue
            kills[name] = difference(old[counted], group[counted]).get("oom_kill", 0)
        else:
            kills[name] = group[counted].get("oom_kill", 0)
    rest = {name: n for name, n in kills.items() if n and not after[name]["leaf"]}
    for name, count in kills.items():
        if after[name]["parent"] in rest:
            rest[after[name]["parent"]] -= count
    return {name: count for name, count in rest.items() if count > 0}


class Attribution:
    """Which groups hold memory, grow, stall, hit a limit or disappear."""

    def __init__(self, root: Path = CGROUPS):
        self.root = root
        self.groups: dict[str, dict] = {}
        self.details: dict[tuple[str, int], tuple[float, dict]] = {}
        self.at: float | None = None

    def detail(self, name: str, group: dict, now: float) -> dict:
        path = self.root / name
        stat = numbers(read_text(path / "memory.stat"))
        counters = stalls(path, ".pressure") | {
            key: stat[key] for key in ("pgscan_direct", "pgsteal_direct") if key in stat
        }
        key = (name, group["inode"])
        earlier = self.details.get(key)
        self.details[key] = (now, counters)
        row = {
            "group": name[-300:],
            "current": group["current"],
            "swap": group["swap"],
            **{part: stat.get(part) for part in ("anon", "file", "shmem")},
        }
        if earlier and now > earlier[0]:
            seconds = now - earlier[0]
            change = difference(earlier[1], counters)
            row["over_s"] = round(seconds, 1)
            row["stall_pct"] = {
                part: round(change[part] / seconds / 1e4, 1)
                for part in ("memory_some", "memory_full", "io_full", "cpu_some")
                if part in change
            }
            row["direct_efficiency"] = efficiency(change)
        return row

    def sample(self, now: float) -> dict:
        groups, partial = scan(self.root)
        first = self.at is None
        growth, oom = {}, []
        for name, group in groups.items():
            old = self.groups.get(name)
            if old and old["inode"] != group["inode"]:
                old = None
            if group["leaf"] and not first:
                growth[name] = group["bytes"] - (old["bytes"] if old else 0)
            events = group["events"]
            if old:
                events = difference(old["events"], events)
            if not first and (events.get("oom") or events.get("oom_kill")):
                oom.append(
                    {
                        "group": name[-300:],
                        "oom": events.get("oom", 0),
                        "oom_kill": events.get("oom_kill", 0),
                    }
                )
        if not first:
            oom += [
                {"group": name[-300:], "oom_kill": count, "ended_child": True}
                for name, count in unseen_kills(self.groups, groups).items()
            ]
        leaves = {name: group for name, group in groups.items() if group["leaf"]}
        chosen = sorted(leaves, key=lambda name: -leaves[name]["bytes"])[:LARGEST]
        growing = sorted(growth, key=lambda name: -growth[name])[:GROWING]
        chosen += [n for n in growing if growth[n] >= MIB and n not in chosen]
        rows = []
        for name in chosen:
            row = self.detail(name, leaves[name], now)
            row["growth"] = growth.get(name)
            rows.append(row)
        gone = [
            {"group": name[-300:], "bytes": group["bytes"]}
            for name, group in self.groups.items()
            if not partial
            and group["leaf"]
            and group["bytes"] >= GONE_BYTES
            and name not in groups
        ]
        result = {
            "growth_s": None if first else round(now - self.at, 1),
            "leaves": rows,
            "leaf_count": len(leaves),
        }
        if oom:
            result["oom"] = oom[:8]
        if gone:
            result["gone"] = sorted(gone, key=lambda item: -item["bytes"])[:4]
        if partial:
            result["partial"] = True
        self.details = {
            key: value
            for key, value in self.details.items()
            if key[0] in groups and groups[key[0]]["inode"] == key[1]
        }
        self.groups, self.at = groups, now
        return result


SHM_KINDS = (
    ("icat-", "kitty-icat"),
    ("PostgreSQL.", "postgresql"),
    (".org.chromium.", "chromium"),
    (".com.google.Chrome.", "chromium"),
    ("lttng-", "lttng"),
    ("pulse-shm-", "pulseaudio"),
    ("sem.", "semaphore"),
)


def shared_memory(root: Path = SHM, proc: Path = Path("/proc")) -> dict:
    """Largest objects of /dev/shm by kind, owner and unit, never by name.

    Unlinked objects are found through open descriptors. One that is only
    mapped stays in `unattributed`: reading its mappings would take a lock
    that a stalled process can hold.
    """
    deadline = time.monotonic() + 0.2
    usage = os.statvfs(root)
    device = root.stat().st_dev
    objects: dict[int, dict] = {}
    partial = False

    def add(info: os.stat_result, name: str, linked: bool) -> dict:
        kind = next((k for prefix, k in SHM_KINDS if name.startswith(prefix)), "other")
        return objects.setdefault(
            info.st_ino,
            {
                "bytes": info.st_blocks * 512,
                "kind": kind,
                "uid": info.st_uid,
                "linked": linked,
                "units": set(),
            },
        )

    # POSIX shared memory names are flat. Bound the walk itself, even
    # when the directory has far more entries than the sample can hold.
    with os.scandir(root) as files:
        for entry in files:
            if len(objects) >= 1024 or time.monotonic() > deadline:
                partial = True
                break
            try:
                if entry.is_file(follow_symlinks=False):
                    add(entry.stat(follow_symlinks=False), entry.name, True)
                else:
                    partial = True
            except OSError:
                continue
    prefix = f"{root}/"
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        if len(objects) >= 1024 or time.monotonic() > deadline:
            partial = True
            break
        try:
            with os.scandir(process / "fd") as descriptors:
                for descriptor in descriptors:
                    if len(objects) >= 1024 or time.monotonic() > deadline:
                        partial = True
                        break
                    target = os.readlink(descriptor.path)
                    if not target.startswith(prefix):
                        continue
                    info = os.stat(descriptor.path)
                    if info.st_dev != device:
                        continue
                    name = target.rsplit("/", 1)[-1]
                    entry = add(info, name, not target.endswith(" (deleted)"))
                    unit = collector.process_unit_from_cgroup(
                        collector.process_cgroup(process.name)
                    )[0]
                    if unit and len(entry["units"]) < 3:
                        entry["units"].add(unit)
        except OSError:
            continue
    used = (usage.f_blocks - usage.f_bfree) * usage.f_frsize
    seen = sum(entry["bytes"] for entry in objects.values())
    largest = sorted(objects.values(), key=lambda entry: -entry["bytes"])[:8]
    return {
        "used": used,
        "size": usage.f_blocks * usage.f_frsize,
        "objects": len(objects),
        "largest": [entry | {"units": sorted(entry["units"])} for entry in largest],
        "unattributed": max(used - seen, 0),
        "partial": partial,
    }


class Desktop:
    """How long the compositor takes to answer an empty Wayland request.

    `wl_display.sync` runs through the event loop that serves every window.
    The compositor reads it without blocking, so a stall in this process
    cannot hold it up; its control socket gives no such guarantee. There is
    one connection and never more than one request outstanding.
    """

    def __init__(self, runtime: Path | None):
        self.runtime = runtime
        self.active = threading.Event()
        self.lock = threading.Lock()
        self.sent: float | None = None
        self.worst: float | None = None

    def connect(self) -> socket.socket:
        candidates = sorted(self.runtime.glob("wayland-*")) if self.runtime else []
        for path in candidates:
            if path.suffix == ".lock":
                continue
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.settimeout(1)
            try:
                connection.connect(str(path))
                return connection
            except OSError:
                connection.close()
        raise ConnectionError("no compositor")

    def ping(self, connection: socket.socket) -> None:
        with self.lock:
            self.sent = time.monotonic()
        # Object 1 is the display; request 0 is sync; the callback is object 2.
        connection.sendall(struct.pack("=III", 1, 12 << 16, 2))
        data, answered = b"", False
        while True:
            while len(data) >= 8:
                target, word = struct.unpack_from("=II", data)
                size, event = word >> 16, word & 0xFFFF
                if size < 8:
                    raise ConnectionError("not a Wayland message")
                if len(data) < size:
                    break
                data = data[size:]
                if target == 2 and event == 0:
                    answered = True
                    with self.lock:
                        took = (time.monotonic() - self.sent) * 1000
                        self.worst = max(self.worst or 0.0, took)
                        self.sent = None
                elif target == 1 and event == 0:
                    raise ConnectionError("compositor reported a protocol error")
                elif target == 1 and event == 1 and answered:
                    return  # delete_id: object 2 may be used again
            try:
                part = connection.recv(4096)
            except TimeoutError:
                continue
            if not part:
                raise ConnectionError("compositor closed the connection")
            data += part

    def take(self) -> float | None:
        """The longest wait since the last call, including one still going on."""
        with self.lock:
            worst, self.worst = self.worst, None
            if self.sent is not None:
                worst = max(worst or 0.0, (time.monotonic() - self.sent) * 1000)
        return None if worst is None else round(worst, 1)

    def run(self) -> None:
        while self.runtime:
            try:
                with closing(self.connect()) as connection:
                    while True:
                        self.ping(connection)
                        # Every five seconds, every second in an incident.
                        self.active.wait(4)
                        time.sleep(1)
            except OSError:
                with self.lock:
                    self.sent = None
                time.sleep(5)


class Writer:
    """Commits rows with a sync of their own, apart from the ten-second sample."""

    def __init__(self, database: Path, host: str, boot_id: str | None):
        self.database, self.host, self.boot_id = database, host, boot_id
        self.rows: queue.Queue = queue.Queue(maxsize=512)
        self.day = ""
        self.spent = 0

    def budget(self, connection: sqlite3.Connection) -> None:
        """What today already holds, so that a restart does not renew it."""
        self.day = stamp()[:10]
        self.spent = connection.execute(
            "SELECT coalesce(sum(length(data)), 0) FROM pressure_sample"
            " WHERE observed_at >= ?",
            (self.day,),
        ).fetchone()[0]

    def room(self, size: int, severe: bool) -> bool:
        today = stamp()[:10]
        if today != self.day:
            self.day, self.spent = today, 0
        return self.spent + size <= (SEVERE_DAY_BYTES if severe else DAY_BYTES)

    def put(self, at: str, incident: str, kind: str, data: str) -> bool:
        try:
            self.rows.put_nowait(
                {
                    "observed_at": at,
                    "host": self.host,
                    "boot_id": self.boot_id,
                    "incident": incident,
                    "kind": kind,
                    "data": data,
                }
            )
        except queue.Full:
            return False
        self.spent += len(data)
        return True

    def open(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database, timeout=collector.DB_BUSY_TIMEOUT_S)
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    def drain(self, connection: sqlite3.Connection, batch: list[dict]) -> None:
        while len(batch) < 512:
            try:
                batch.append(self.rows.get_nowait())
            except queue.Empty:
                break
        store.insert(connection, "pressure_sample", batch)
        connection.commit()
        batch.clear()

    def run(self, connection: sqlite3.Connection) -> None:
        batch: list[dict] = []
        while True:
            if not batch:
                batch.append(self.rows.get())
            time.sleep(COMMIT_EVERY)
            try:
                self.drain(connection, batch)
            except sqlite3.Error as error:
                connection.rollback()
                print(f"flight recorder: {error!r}", file=sys.stderr, flush=True)


class Recorder:
    """Decides when an incident starts and ends, and what each second records."""

    def __init__(
        self,
        writer: Writer,
        desktop: Desktop,
        *,
        attribution: Attribution | None = None,
        state=host_state,
        shm=shared_memory,
    ):
        self.writer, self.desktop = writer, desktop
        self.attribution = attribution or Attribution()
        self.state, self.shm = state, shm
        self.before: deque[tuple[str, dict]] = deque(maxlen=BEFORE)
        self.window: deque[tuple[float, float]] = deque(maxlen=5)
        self.last: tuple[float, dict] | None = None
        self.next_scan = 0.0
        self.incident: str | None = None

    def reasons(self, row: dict, state: dict) -> list[str]:
        found = []
        seconds = sum(length for length, _ in self.window)
        if len(self.window) == self.window.maxlen and seconds:
            row["window_full_pct"] = round(
                sum(length * share for length, share in self.window) / seconds, 1
            )
            if row["window_full_pct"] >= STALLED:
                found.append("memory_stall")
        if row["vm"].get("oom_kill"):
            found.append("oom_kill")
        if (row["desktop_ms"] or 0) >= UNANSWERED_MS:
            found.append("desktop")
        # Full swap alone can last for days. Both must be nearly gone.
        total, swap = state["total_mib"], state["swap_total_mib"]
        gauges = state["gauges"]
        if (
            total
            and gauges.get("avail_mib", total) < total * 0.05
            and gauges.get("swap_free_mib", 0) <= swap * 0.05
        ):
            found.append("exhausted")
        return found

    def tick(self, now: float, late: float) -> None:
        state = self.state()
        previous, self.last = self.last, (now, state)
        if previous is None or now <= previous[0]:
            return
        seconds = now - previous[0]
        row = host_change(previous[1], state, seconds)
        # Lateness is this process waiting to run, which can also explain a
        # slow answer from the desktop.
        row |= {"late_ms": round(late * 1000, 1), "desktop_ms": self.desktop.take()}
        self.window.append((seconds, row["stall_pct"].get("memory_full", 0.0)))
        reasons = self.reasons(row, state)
        if self.incident or reasons or now >= self.next_scan:
            row |= self.attribution.sample(now)
            self.next_scan = now + IDLE_SCAN
        at = stamp()
        if self.incident is None:
            if not reasons:
                self.before.append((at, row))
                return
            self.begin(now, at)
        self.record(now, at, row, reasons)

    def begin(self, now: float, at: str) -> None:
        self.incident, self.started = at, now
        self.size = self.dropped = 0
        self.seen: set[str] = set()
        self.severe = False
        self.fast_until = self.next_shm = now
        self.peak = {"memory_full_pct": 0.0, "desktop_ms": None, "oom_kill": 0}
        self.least: int | None = None
        self.growth: Counter = Counter()
        self.desktop.active.set()

    def record(self, now: float, at: str, row: dict, reasons: list[str]) -> None:
        if reasons:
            self.troubled = now
        if set(reasons) - self.seen:
            self.seen |= set(reasons)
            self.fast_until = now + FAST
        self.severe |= (
            bool(self.seen - {"memory_stall"})
            or row.get("window_full_pct", 0) >= SEVERE
        )
        for early_at, early in self.before:
            self.write(early_at, "before", early)
        self.before.clear()
        row["reasons"] = reasons
        if now >= self.next_shm:
            self.next_shm = now + SHM_PERIOD
            try:
                row["dev_shm"] = self.shm()
            except OSError as error:
                row["dev_shm"] = {"error": type(error).__name__}
        peak = self.peak
        peak["memory_full_pct"] = max(
            peak["memory_full_pct"], row["stall_pct"].get("memory_full", 0.0)
        )
        if row["desktop_ms"] is not None:
            peak["desktop_ms"] = max(peak["desktop_ms"] or 0.0, row["desktop_ms"])
        peak["oom_kill"] += row["vm"].get("oom_kill", 0)
        if (available := row.get("avail_mib")) is not None:
            self.least = min(available, available if self.least is None else self.least)
        for leaf in row["leaves"]:
            self.growth[leaf["group"]] += leaf["growth"] or 0
        self.write(at, "sample", row)
        if now - self.troubled >= CALM:
            self.end(now, at)

    def end(self, now: float, at: str) -> None:
        summary = {
            "seconds": round(now - self.started, 1),
            "reasons": sorted(self.seen),
            "peak": self.peak,
            "least_avail_mib": self.least,
            "net_growth": dict((+self.growth).most_common(5)),
            "dropped": self.dropped,
        }
        self.write(at, "end", summary, always=True)
        self.incident = None
        self.desktop.active.clear()

    def write(self, at: str, kind: str, row: dict, always: bool = False) -> None:
        data = json.dumps(row, separators=(",", ":"))
        fits = self.size + len(data) <= INCIDENT_BYTES and self.writer.room(
            len(data), self.severe
        )
        if (always or fits) and self.writer.put(at, self.incident, kind, data):
            self.size += len(data)
        else:
            self.dropped += 1

    def interval(self, now: float) -> float:
        return SLOW_TICK if self.incident and now >= self.fast_until else TICK

    def run(self) -> None:
        target = time.monotonic()
        while True:
            now = time.monotonic()
            try:
                self.tick(now, max(now - target, 0.0))
            except Exception as error:  # noqa: BLE001 - one bad reading must not end the recorder
                print(f"flight recorder: {error!r}", file=sys.stderr, flush=True)
            # Late ticks are not made up for: each row states its own length.
            target = time.monotonic() + self.interval(now)
            time.sleep(max(target - time.monotonic(), 0.0))


def start(database: Path, host: str, boot_id: str | None, runtime: Path | None) -> None:
    def record() -> None:
        with collector.writer_guard(database):
            writer = Writer(database, host, boot_id)
            with closing(writer.open()) as connection:
                writer.budget(connection)
                desktop = Desktop(runtime)
                recorder = Recorder(writer, desktop)
                for name, run in (
                    ("desktop-heartbeat", desktop.run),
                    ("flight-recorder", recorder.run),
                ):
                    threading.Thread(target=run, name=name, daemon=True).start()
                writer.run(connection)

    threading.Thread(target=record, name="flight-writer", daemon=True).start()


def incidents(database: Path, since: str, only: str | None = None) -> dict[str, list]:
    """Rows as (time, boot, kind, data) by incident, across sealed files.

    Without `only`, the last row of each incident since `since`.
    """
    found: dict[str, list] = {}

    def collect(db: sqlite3.Connection, _segment: str, _active: bool) -> None:
        if not db.execute("PRAGMA table_info(pressure_sample)").fetchone():
            return
        clause, value = "incident = ?", only
        if not only:
            clause, value = (
                "id IN (SELECT max(id) FROM pressure_sample"
                " WHERE observed_at >= ? GROUP BY incident)",
                since,
            )
        for row in db.execute(
            "SELECT incident, observed_at, boot_id, kind, data FROM pressure_sample"
            f" WHERE {clause} ORDER BY observed_at, id",
            (value,),
        ):
            found.setdefault(row[0], []).append((*row[1:4], json.loads(row[4])))

    segments.visit_history(database, collect)
    return found


def outcome(rows: list, boot_id: str | None, now: datetime) -> str:
    at, boot, kind, data = rows[-1]
    if kind == "end":
        lost = f", {data['dropped']} rows over budget" if data["dropped"] else ""
        return f"{data['seconds']:.0f}s{lost}"
    if boot != boot_id:
        return f"cut off by a reboot after {at}"
    if now - datetime.fromisoformat(at) < timedelta(seconds=60):
        return "still going on"
    return f"no end recorded after {at}: collector restart or full budget"


def mib(value: float | None) -> str:
    return "-" if value is None else f"{value / MIB:.0f}"


def shown(value: object) -> str:
    return "-" if value is None else str(value)


def report(database: Path, boot_id: str | None, now: float, only: str | None) -> str:
    moment = datetime.fromtimestamp(now, UTC)
    since = (moment - timedelta(days=7)).isoformat()
    found = incidents(database, since, only)
    if not found:
        return f"No incident {only}." if only else "No incidents in the last 7 days."
    lines = []
    if not only:
        for incident, rows in sorted(found.items()):
            _, _, kind, data = rows[-1]
            line = f"{incident}  {outcome(rows, boot_id, moment)}"
            if data.get("reasons"):
                line += f"  {','.join(data['reasons'])}"
            if kind == "end":
                peak = data["peak"]
                line += (
                    f"  memory full {peak['memory_full_pct']}%"
                    f"  desktop {shown(peak['desktop_ms'])} ms"
                    f"  kills {peak['oom_kill']}"
                )
            lines.append(line)
        lines.append("Details: sinnix resources --incidents ID")
        return "\n".join(lines)
    ((incident, rows),) = found.items()
    lines.append(f"{incident}  {outcome(rows, boot_id, moment)}")
    lines.append(
        f"{'UTC':12} {'full%':>6} {'avail':>7} {'swapfree':>8} {'shm':>6} {'zRAM':>6} {'in/s':>7} {'out/s':>7}"
        f" {'direct':>7} {'desktop':>8} {'late':>7}  largest growth, MiB"
    )
    for at, _, kind, data in rows:
        if kind == "end":
            continue
        grown = max(
            data.get("leaves", []), key=lambda leaf: leaf["growth"] or 0, default=None
        )
        note = ""
        if grown and (grown["growth"] or 0) >= MIB:
            note = f"{mib(grown['growth'])} {grown['group'].rsplit('/', 1)[-1]}"
        lines.append(
            f"{at[11:23]} {shown(data['stall_pct'].get('memory_full')):>6}"
            f" {shown(data.get('avail_mib')):>7} {shown(data.get('swap_free_mib')):>8}"
            f" {shown(data.get('dev_shm_mib')):>6} {shown(data.get('zram_mem_used_mb')):>6}"
            f" {shown(data.get('in_mib_s')):>7} {shown(data.get('out_mib_s')):>7}"
            f" {shown(data['direct_efficiency']):>7} {shown(data['desktop_ms']):>8}"
            f" {data['late_ms']:>7}  {'(before) ' if kind == 'before' else ''}{note}"
        )
        for event in data.get("oom", []):
            lines.append(
                f"  out of memory: {event['oom_kill']} kills in"
                f" {'a group that ended under ' if event.get('ended_child') else ''}"
                f"{event['group']}"
            )
        for group in data.get("gone", []):
            lines.append(f"  ended: {group['group']} held {mib(group['bytes'])} MiB")
    scans = [data for _, _, kind, data in rows if data.get("leaves")]
    if scans:
        worst = max(scans, key=lambda d: d["stall_pct"].get("memory_full", 0))
        lines.append(
            f"At the worst host stall with a group sample, MiB available {shown(worst.get('avail_mib'))},"
            f" free {shown(worst.get('free_mib'))}, active file {shown(worst.get('active_file_mib'))},"
            f" inactive file {shown(worst.get('inactive_file_mib'))}."
        )
        lines.append(
            f"zram held {shown(worst.get('zram_orig_mb'))} MiB in"
            f" {shown(worst.get('zram_mem_used_mb'))} MiB of RAM."
            " Timeline in/s and out/s measure swap traffic in MiB/s."
        )
        lines.append("Groups at the worst stall, MiB")
        lines.append(
            f"{'ram':>7} {'swap':>7} {'anon':>7} {'file':>7} {'shmem':>7} {'full%':>6}"
        )
        for leaf in worst["leaves"]:
            parts = (leaf[p] for p in ("current", "swap", "anon", "file", "shmem"))
            full = leaf.get("stall_pct", {}).get("memory_full")
            lines.append(
                " ".join(f"{mib(p):>7}" for p in parts)
                + f" {shown(full):>6}  {leaf['group']}"
            )
    shm = [
        data["dev_shm"] for _, _, _, data in rows if "used" in data.get("dev_shm", {})
    ]
    if shm:
        most = max(shm, key=lambda item: item["used"])
        lines.append(
            f"/dev/shm at most {mib(most['used'])} of {mib(most['size'])} MiB,"
            f" {mib(most['unattributed'])} unattributed"
        )
        for entry in most["largest"]:
            lines.append(
                f"{mib(entry['bytes']):>7} {entry['kind']} uid {entry['uid']}"
                f" {'' if entry['linked'] else 'unlinked '}{' '.join(entry['units'])}"
            )
    return "\n".join(lines)
