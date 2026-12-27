"""Buddy allocator, compaction and short, isolated tracefs observations."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import struct
import sys
import threading
import time
from collections import Counter, deque
from datetime import UTC, datetime
from pathlib import Path

from . import segments

TRACE = Path("/sys/kernel/tracing/instances/sinnix-fragmentation")
THP = Path("/sys/kernel/mm/transparent_hugepage")
POLL = 0.25
PERIOD = 5
COOLDOWN = 300
COUNTERS = frozenset(
    """
    pgalloc_normal pgalloc_dma32 pgscan_direct pgscan_kswapd pgsteal_direct
    pgsteal_kswapd pgmigrate_success pgmigrate_fail pswpin pswpout allocstall_normal
    allocstall_movable nr_free_pages nr_free_cma nr_unevictable nr_mlock nr_zspages
    nr_slab_reclaimable nr_slab_unreclaimable nr_foll_pin_acquired nr_foll_pin_released
    oom_kill pgfault pgmajfault
""".split()
)


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS fragmentation_sample (
          id INTEGER PRIMARY KEY,
          observed_at TEXT NOT NULL, host TEXT NOT NULL, boot_id TEXT,
          kind TEXT NOT NULL, data TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS fragmentation_time
          ON fragmentation_sample(kind, observed_at);
    """)


def buddy(text):
    return {
        fields[1].rstrip(",") + ":" + fields[3]: list(map(int, fields[4:]))
        for line in text.splitlines()
        if len(fields := line.split()) >= 8 and fields[0] == "Node"
    }


def observe(window, zones):
    """Count eligible blocks, not pages. Never count the legacy DMA reserve."""
    for zone, counts in zones.items():
        entry = window.setdefault(zone, [0, sum(counts[3:]), 0])
        n = sum(counts[3:])
        entry[0] += 1
        entry[1] = min(entry[1], n)
        entry[2] += int(n == 0)
    return any(z.endswith(":Normal") and sum(c[3:]) <= 8 for z, c in zones.items())


def optional(fn, *args):
    try:
        return fn(*args)
    except (OSError, ValueError, IndexError, struct.error) as error:
        return {"error": type(error).__name__}


def selected(path):
    return path.read_text().split("[", 1)[1].split("]", 1)[0]


def fast():
    vm = {
        key: int(value)
        for key, value in map(str.split, Path("/proc/vmstat").read_text().splitlines())
        if key in COUNTERS or key.startswith(("compact_", "thp_"))
    }
    return {
        "vm": vm,
        "zram_bytes": optional(
            lambda: list(
                map(int, Path("/sys/block/zram0/mm_stat").read_text().split()[:3])
            )
        ),
        "enabled": optional(selected, THP / "enabled"),
        "defrag": optional(selected, THP / "defrag"),
        "memory_full_us": optional(
            lambda: int(
                Path("/proc/pressure/memory")
                .read_text()
                .split("full ")[1]
                .split("total=")[1]
            )
        ),
    }


def slab_bytes(text, page_size):
    # Slabinfo v2.1: pages per slab and allocated slabs, including slack.
    return {
        f[0]: int(f[5]) * int(f[14]) * page_size
        for line in text.splitlines()
        if len(f := line.split()) >= 16 and f[12] == "slabdata"
    }


def slab_leaders(current, previous):
    growth = {k: v - previous.get(k, 0) for k, v in current.items()} if previous else {}
    return {
        "largest_bytes": dict(Counter(current).most_common(12)),
        "growth_bytes": dict((+Counter(growth)).most_common(12)),
    }


def sample_pages(zoneinfo, flags):
    """Systematic, bounded sample of aligned groups. No PFNs leave this function."""
    masks = {"slab": 7, "pgtable": 26, "unevictable": 18, "lru": 5, "anon": 12}
    counts = Counter()
    for zone in re.split(r"(?m)^Node \d+, zone\s+", zoneinfo):
        if not zone.startswith("Normal") or "start_pfn:" not in zone:
            continue
        start = int(zone.split("start_pfn:")[1].split()[0])
        end = start + int(zone.split("spanned")[1].split()[0])
        stride = max(1, (end - start) // (512 * 256))
        for pfn in range((start + 511) // 512 * 512, end - 511, stride * 512):
            flags.seek(pfn * 8)
            data = flags.read(4096)
            if len(data) < 4096:
                break
            block = struct.unpack("=512Q", data)
            if any(x & (1 << 20) for x in block):  # KPF_NOPAGE
                continue
            counts["blocks"] += 1
            counts["groups"] += 64
            for key, bit in masks.items():
                counts[key + "_pages"] += sum(bool(x & (1 << bit)) for x in block)
            hits = [bool(x & ((1 << 7) | (1 << 26))) for x in block]
            counts["slab_pt_blocks"] += int(any(hits))
            counts["slab_pt_groups"] += sum(
                any(hits[i : i + 8]) for i in range(0, 512, 8)
            )
            if counts["blocks"] == 256:
                return dict(counts)
    return dict(counts)


def composition():
    with Path("/proc/kpageflags").open("rb", buffering=0) as flags:
        return sample_pages(Path("/proc/zoneinfo").read_text(), flags)


EVENTS = {
    "kmem/mm_page_alloc": "order >= 3",
    "kmem/mm_page_alloc_extfrag": "alloc_order >= 3 || alloc_migratetype == 0",
    "compaction/mm_compaction_try_to_compact_pages": "",
    "compaction/mm_compaction_end": "",
    "compaction/mm_compaction_migratepages": "",
    "vmscan/mm_vmscan_direct_reclaim_begin": "",
    "vmscan/mm_vmscan_wakeup_kswapd": "order >= 3",
    "compaction/mm_compaction_wakeup_kcompactd": "",
}


def process_name(tid):
    # A worker's comm (e.g. tokio-rt-worker) rarely identifies the allocator.
    # Best effort only: exit or ID reuse is possible before we drain the ring.
    try:
        proc = Path("/proc") / str(int(tid))
        exe = os.readlink(proc / "exe").rsplit("/", 1)[-1][:48]
    except (OSError, ValueError):
        return None
    try:
        # Distinguish shared runtimes without storing command lines or paths.
        leaf = (proc / "cgroup").read_text().strip().rsplit("/", 1)[-1]
        if leaf.endswith(".service"):
            return f"{exe}@{leaf[:64]}"
    except (OSError, ValueError):
        pass
    return exe


def aggregate(lines):
    totals, actors = Counter(), Counter()
    migrated = failed = 0
    names = {}
    coverage = None
    for line in lines:
        if "entries-in-buffer/entries-written:" in line:
            coverage = line.split("entries-written:")[1].split()[0]
        if ": mm_" not in line:
            continue
        who, event = line.split(": mm_", 1)
        comm, _, tid = who.split("[")[0].strip().rpartition("-")
        if tid not in names and len(names) < 512:
            names[tid] = process_name(tid)
        actor = names.get(tid) or comm[:16] or "unknown"
        kind, _, args = event.partition(": ")
        fields = dict(re.findall(r"(\w+)=([^\s,]+)", args))
        # mm_page_alloc fires on failure too. Linux prints PFN 0 for
        # ULONG_MAX; on this workstation PFN 0 is never allocatable.
        if kind == "page_alloc" and fields.get("pfn") in (
            "0x0",
            "0",
            "0xffffffffffffffff",
        ):
            kind = "page_alloc_failed"
        if kind == "compaction_migratepages":
            migrated += int(fields.get("nr_migrated", 0))
            failed += int(fields.get("nr_failed", 0))
        order = fields.get(
            "order", fields.get("alloc_order", fields.get("status", "-"))
        )
        if kind == "page_alloc_extfrag":
            order += (
                "/"
                + fields.get("alloc_migratetype", "?")
                + "<-"
                + fields.get("fallback_migratetype", "?")
            )
        label = kind + "/" + order
        totals[label] += 1
        actors[actor + " " + label] += 1
    return {
        "buffered/written": coverage,
        "events": totals,
        "top_actors": dict(actors.most_common(24)),
        "migrated": migrated,
        "failed": failed,
    }


def trace():
    # A separate instance leaves any global trace intact. Only enable events
    # after filters are installed. systemd removes the instance on abrupt exit.
    TRACE.mkdir()
    try:
        switch = TRACE / "tracing_on"
        switch.write_text("0")
        (TRACE / "buffer_size_kb").write_text("64")
        for event, condition in EVENTS.items():
            path = TRACE / "events" / event
            if condition:
                (path / "filter").write_text(condition)
            (path / "enable").write_text("1")
        switch.write_text("1")
        time.sleep(1)
        switch.write_text("0")
        with (TRACE / "trace").open(errors="replace") as stream:
            return aggregate(stream)
    finally:
        TRACE.rmdir()


def stamp():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class Sampler:
    """Independent sampling clock, existing collector transaction and retention."""

    def __init__(self):
        self.pending = deque(maxlen=256)
        self.slabs = {}
        self.next_trace = self.next_detail = 0.0
        self.last = {}
        self.window = {}
        self.next_fast = 0.0

    def emit(self, kind, data, at=None):
        if len(self.pending) == self.pending.maxlen:
            print(
                "fragmentation sampler: backlog full, dropping oldest sample",
                file=sys.stderr,
            )
        self.pending.append(
            (at or stamp(), kind, json.dumps(data, separators=(",", ":")))
        )

    def flush(self, conn, host, boot_id):
        for _ in range(len(self.pending)):
            at, kind, data = self.pending.popleft()
            conn.execute(
                "INSERT INTO fragmentation_sample(observed_at,host,boot_id,kind,data) VALUES(?,?,?,?,?)",
                (at, host, boot_id, kind, data),
            )

    def incident(self, reason, zones, at):
        result = {
            "reason": reason,
            "buddy_at_trigger": zones,
            "trace": optional(trace),
            "pages": optional(composition),
        }
        self.emit("incident", result, at)

    def poll(self):
        now = time.monotonic()
        zones = buddy(Path("/proc/buddyinfo").read_text())
        if not zones:
            raise ValueError("empty buddyinfo")
        reason = "low_normal" if observe(self.window, zones) else None
        if now >= self.next_fast:
            data = fast()
            data.update(buddy=zones, window=self.window)
            self.emit("sample", data)
            self.window = {}
            self.next_fast = now + PERIOD
            vm = data["vm"]
            for key, threshold in (
                ("thp_fault_fallback", 1000),
                ("compact_stall", 50),
                ("oom_kill", 1),
            ):
                if (
                    key in vm
                    and key in self.last
                    and vm[key] - self.last[key] >= threshold
                ):
                    reason = key
            self.last = vm
        if reason and now >= self.next_trace:
            self.next_trace = now + COOLDOWN
            threading.Thread(
                target=self.incident, args=(reason, zones, stamp()), daemon=True
            ).start()
        if now >= self.next_detail:
            self.next_detail = now + 60
            detail = {
                "pagetypeinfo": optional(Path("/proc/pagetypeinfo").read_text),
                "extfrag": optional(
                    Path("/sys/kernel/debug/extfrag/extfrag_index").read_text
                ),
                "slabs": optional(self.slab_sample),
            }
            self.emit("detail", detail)

    def slab_sample(self):
        slabs = slab_bytes(
            Path("/proc/slabinfo").read_text(), os.sysconf("SC_PAGE_SIZE")
        )
        leaders = slab_leaders(slabs, self.slabs)
        self.slabs = slabs
        return leaders

    def run(self):
        while True:
            try:
                self.poll()
            except Exception as error:  # noqa: BLE001 - keep an optional probe failure local
                print(f"fragmentation sampler: {error!r}", file=sys.stderr, flush=True)
                time.sleep(PERIOD)
            else:
                time.sleep(POLL)


def report(database, boot_id, since):
    rows = []
    incidents = []

    def collect(db, _segment, _active):
        if not db.execute("PRAGMA table_info(fragmentation_sample)").fetchone():
            return
        for kind, dest in (("sample", rows), ("incident", incidents)):
            for at, data in db.execute(
                "SELECT observed_at, data FROM fragmentation_sample "
                "WHERE kind=? AND observed_at>=? AND boot_id=? ORDER BY observed_at",
                (kind, since, boot_id),
            ):
                dest.append((at, json.loads(data)))

    segments.visit_history(database, collect)
    if not rows:
        return "No recent fragmentation samples for this boot."
    rows.sort(key=lambda row: row[0])
    start, first = rows[0]
    end, last = rows[-1]
    result = [
        f"{start} to {end} ({len(rows)} samples). THP enabled={last['enabled']} defrag={last['defrag']}"
    ]
    for zone, counts in last["buddy"].items():
        windows = [v["window"][zone] for _, v in rows if zone in v["window"]]
        result.append(
            f"{zone} free blocks order >=3: latest {sum(counts[3:])}, min {min(w[1] for w in windows)}, "
            f"empty {sum(w[2] for w in windows)}/{sum(w[0] for w in windows)} polls. By order: {counts}"
        )
    if len(rows) > 1:
        result.append("Counter changes over sample interval")
        for key in (
            "compact_stall",
            "compact_fail",
            "compact_success",
            "compact_daemon_wake",
            "pgmigrate_success",
            "pgmigrate_fail",
            "pgscan_direct",
            "pgscan_kswapd",
            "thp_fault_alloc",
            "thp_fault_fallback",
            "oom_kill",
        ):
            if key in first["vm"] and key in last["vm"]:
                result.append(f"{key} {last['vm'][key] - first['vm'][key]}")
    if incidents:
        at, item = max(incidents, key=lambda row: row[0])
        result.append(
            f"Latest of {len(incidents)} triggered samples at {at} ({item['reason']})"
        )
        for key, value in item.items():
            if key != "reason":
                result.append(f"{key} {json.dumps(value, ensure_ascii=True)}")
    return "\n".join(result)
