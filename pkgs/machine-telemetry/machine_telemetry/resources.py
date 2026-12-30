"""Who holds this machine's memory, and with --detail what each owner is doing."""

import argparse
import os
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from statistics import median

from sinnix_lib.values import read_text

from . import collector, flight, fragmentation, ledger, segments, timeline

DATABASE = Path("/realm/state/machine-telemetry/telemetry.sqlite")
MIB = 1024**2
GAUGES = {
    "available MiB": "mem_avail_mb",
    "anonymous MiB": "mem_anon_mb",
    "cache+buffers MiB": "mem_file_cache_mb",
    "  incl shmem MiB": "mem_shmem_mb",
    "reclaimable slab MiB": "mem_slab_reclaimable_mb",
    "swap used MiB": "swap_used_mb",
    "zram original MiB": "zram_orig_mb",
    "zram RAM MiB": "zram_mem_used_mb",
    "load 1m": "load_1m",
    "CPU package W": "cpu_package_w",
    "CPU some %": "cpu_psi_some_avg10",
    "IO some %": "io_psi_some_avg10",
    "IO full %": "io_psi_full_avg10",
    "memory some %": "memory_psi_some_avg10",
    "memory full %": "memory_psi_full_avg10",
}
RATES = {
    "direct scan": "pgscan_direct",
    "kswapd scan": "pgscan_kswapd",
    "direct reclaim": "pgsteal_direct",
    "kswapd reclaim": "pgsteal_kswapd",
    "file refault": "workingset_refault_file",
    "swap in": "pswpin",
    "swap out": "pswpout",
}


def stamp(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")


def history(database, boot_id, boot, now):
    windows = [(boot + 300, boot + 600), (max(boot, now - 300), now)]
    metrics = [[], []]
    owners = defaultdict(lambda: [[], []])
    oom = Counter()

    def collect(db, _segment, _active):
        if (
            db.execute("SELECT max(observed_at) FROM metric_sample").fetchone()[0] or ""
        ) < stamp(boot):
            return
        for i, (start, end) in enumerate(windows):
            if end > now:
                continue
            args = (stamp(start), stamp(end), boot_id)
            where = " WHERE observed_at BETWEEN ? AND ? AND boot_id=?"
            metrics[i].extend(
                dict(row)
                for row in db.execute(
                    "SELECT * FROM metric_sample" + where + " ORDER BY observed_at",
                    args,
                )
            )
            for row in db.execute(
                "SELECT label,scope,control_group,memory_current_bytes, memory_anon_bytes, memory_file_bytes, memory_shmem_bytes, memory_kernel_bytes, memory_swap_current_bytes FROM cgroup_memory_sample"
                + where
                + " AND scope IN ('system','user')",
                args,
            ):
                key = row["label"], row["scope"], row["control_group"]
                if key[2].startswith("/") and ".." not in Path(key[2]).parts:
                    owners[key][i].append(dict(row))
        # One OOM may have several victim lines. Only count constraint records.
        for (line,) in db.execute(
            "SELECT raw_line FROM kill_event WHERE observed_at BETWEEN ? AND ? AND boot_id=? AND killer='memcg-oom'",
            (stamp(boot), stamp(now), boot_id),
        ):
            if "constraint=CONSTRAINT_MEMCG," in line:
                oom["local"] += 1
            elif "global_oom" in line and "constraint=CONSTRAINT_NONE," in line:
                oom["global"] += 1
            else:
                oom["other"] += 1

    segments.visit_history(database, collect)
    return metrics, owners, oom


def middle(rows, field):
    values = [row[field] for row in rows if row.get(field) is not None]
    return median(values) if values else None


def rate(before, after, key, elapsed):
    a, b = before.get(key), after.get(key)
    if a is not None and b is not None and b >= a and elapsed > 0:
        return (b - a) / elapsed
    return None


def window_rates(rows):
    if len(rows) < 2:
        return {}
    first, last = rows[0], rows[-1]
    elapsed = (
        datetime.fromisoformat(last["observed_at"])
        - datetime.fromisoformat(first["observed_at"])
    ).total_seconds()
    return {key: rate(first, last, "vmstat_" + key, elapsed) for key in RATES.values()}


def cpu_ticks():
    with open("/proc/stat") as stream:
        return list(map(int, stream.readline().split()[1:9]))


def cpu_split(start, end):
    delta = [b - a for a, b in zip(start, end, strict=False)]
    total = sum(delta)
    if total <= 0 or min(delta) < 0:
        return "unavailable"
    idle, wait, steal = delta[3], delta[4], delta[7]
    busy = total - idle - wait - steal
    return "  ".join(
        f"{name} {100 * ticks / total:.1f}%"
        for name, ticks in zip(
            ("busy", "idle", "iowait", "steal"), (busy, idle, wait, steal), strict=False
        )
    )


def counters(root, name):
    return {
        k: int(v)
        for k, v in (
            line.split() for line in (read_text(root / name) or "").splitlines()
        )
    }


def usage(root):
    try:
        return root.stat().st_ino, counters(root, "cpu.stat")
    except OSError:
        return None, {}


def fmt(value, divisor=1, digits=0):
    return "-" if value is None else f"{value / divisor:.{digits}f}"


PARTS = ("anon", "file", "shmem", "kernel", "swap_current")


def owner_name(key):
    label, scope, _ = key
    return f"{scope}.{label[5:]}" if label.startswith("unit:") else label


def live_sample(owners):
    roots = {key: collector.cgroup_path(key[2]) for key in owners}
    before = {key: usage(root) for key, root in roots.items()}
    zones = collector.discover_rapl()
    energy = collector.read_rapl_energy(zones)
    ticks = cpu_ticks()
    start = time.monotonic()
    vm = collector.vmstat_metrics()
    time.sleep(0.5)
    current = collector.vmstat_metrics()
    elapsed = time.monotonic() - start
    split = cpu_split(ticks, cpu_ticks())
    after = {key: usage(root) for key, root in roots.items()}
    watts = collector.rapl_watts(
        zones, energy, collector.read_rapl_energy(zones), elapsed
    )
    live = {
        "cpu_package_w": watts.get("package-0"),
        **collector.memory_metrics(),
        **collector.swap_tier_metrics(),
        **current,
        "load_1m": os.getloadavg()[0],
    }
    for resource in ("cpu", "memory", "io"):
        psi = collector.parse_psi("/proc/pressure/" + resource)
        live.update({resource + "_psi_" + key: value for key, value in psi.items()})
    rates = {key: rate(vm, current, "vmstat_" + key, elapsed) for key in RATES.values()}
    rows = []
    for key, root in roots.items():
        label, scope, path = key
        old, recent = [middle(group, "memory_current_bytes") for group in owners[key]]
        sample = (
            collector.cgroup_memory_sample(
                "", "", None, label=label, scope=scope, control_group=path
            )
            or {}
        )
        ram = sample.get("memory_current_bytes")
        change = ram - old if ram is not None and old is not None else None
        values = [old, recent, ram, change] + [
            sample.get("memory_" + field + "_bytes") for field in PARTS
        ]
        cores = None
        if before[key][0] == after[key][0]:
            cores = rate(before[key][1], after[key][1], "usage_usec", elapsed * 1e6)
        stalls = [
            collector.parse_psi(str(root / (kind + ".pressure"))).get("some_avg10")
            for kind in ("cpu", "memory", "io")
        ]
        local = counters(root, "memory.events.local")
        name = owner_name(key)
        rows.append(
            (
                ram or 0,
                name,
                key,
                [fmt(v, MIB) for v in values]
                + [fmt(cores, 1, 2)]
                + [fmt(v, 1, 1) for v in stalls]
                + [fmt(local.get("oom")), fmt(sample.get("memory_events_oom_kill"))],
            )
        )
    return live, rates, split, elapsed, rows


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="See docs/resource-control.md for windows and counter scope.",
    )
    parser.add_argument(
        "--owner",
        help="show memory composition across windows for one owner listed by the summary",
    )
    parser.add_argument(
        "--detail",
        action="store_true",
        help="compare load, stalls, reclaim and nested owners with this boot's start",
    )
    parser.add_argument(
        "--fragmentation",
        action="store_true",
        help="show buddy minima, VM deltas and triggered evidence for the last five minutes",
    )
    parser.add_argument(
        "--incidents",
        nargs="?",
        const="",
        metavar="ID",
        help="list the last week's recorded pressure incidents, or show one",
    )
    parser.add_argument(
        "--timeline",
        nargs="?",
        const=2,
        type=int,
        metavar="HOURS",
        help="show RAM peaks, swap traffic, CPU, memory and I/O stalls for the last HOURS (default 2)",
    )
    args = parser.parse_args()
    if args.timeline is not None:
        if (
            args.detail
            or args.owner
            or args.incidents is not None
            or args.fragmentation
        ):
            parser.error("--timeline takes no other filter")
        if args.timeline < 1:
            parser.error("hours must be positive")
        try:
            print(timeline.report(DATABASE, time.time(), args.timeline))
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            parser.exit(1, f"Telemetry unavailable: {error}\n")
        return
    if args.incidents is not None:
        if args.detail or args.owner or args.fragmentation:
            parser.error("--incidents takes no other filter")
        try:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            print(flight.report(DATABASE, boot, time.time(), args.incidents or None))
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            parser.exit(1, f"Telemetry unavailable: {error}\n")
        return
    if args.fragmentation:
        if args.detail or args.owner:
            parser.error("--fragmentation takes no owner or detail filter")
        try:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            print(fragmentation.report(DATABASE, boot, stamp(time.time() - 300)))
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            parser.exit(1, f"Telemetry unavailable: {error}\n")
        return
    if not (args.detail or args.owner):
        try:
            print(ledger.report(DATABASE, time.time()))
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            parser.exit(1, f"Telemetry unavailable: {error}\n")
        return
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    now = time.time()
    boot = now - time.clock_gettime(time.CLOCK_BOOTTIME)
    try:
        metrics, owners, oom = history(DATABASE, boot_id, boot, now)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        parser.exit(1, f"Telemetry unavailable: {error}\n")
    if args.owner:
        owners = {
            key: value for key, value in owners.items() if owner_name(key) == args.owner
        }
        if not owners:
            parser.error("owner absent from both windows")
    live, rates, split, elapsed, rows = live_sample(owners)
    print(f"Boot {stamp(boot)}   now {stamp(now)}   uptime {(now - boot) / 3600:.2f}h")
    print(
        "Boot excludes startup minutes 0–5. Check load and pressure before treating a window as idle."
    )
    print(f"CPU over {elapsed:.2f}s ({os.cpu_count()} logical)  {split}")
    for title, group in zip(("Boot +5–10m", "Last 5m"), metrics, strict=False):
        span = (
            f"{group[0]['observed_at']} to {group[-1]['observed_at']}"
            if group
            else "unavailable"
        )
        print(f"{title} median  n={len(group)}  {span}")
    print(f"{'Host (PSI avg10)':24} {'boot':>10} {'recent':>10} {'live':>10}")
    for title, key in GAUGES.items():
        values = [middle(group, key) for group in metrics] + [live.get(key)]
        print(
            f"{title:24}",
            " ".join(f"{fmt(v, 1, 0 if 'MiB' in title else 2):>10}" for v in values),
        )
    print("Pages/s (window means, live short sample)")
    columns = [window_rates(group) for group in metrics] + [rates]
    for title, key in RATES.items():
        print(
            f"{title:24}", " ".join(f"{fmt(col.get(key), 1, 1):>10}" for col in columns)
        )
    print(
        f"Boot OOM kills (vmstat, all scopes) {fmt(live.get('vmstat_oom_kill'))}. Recorded constraint lines: cgroup {oom['local']}, global {oom['global']}, other {oom['other']} (partial coverage possible)."
    )
    print(
        "Owners in MiB, nested (do not sum). File includes shmem. Δ = live − boot. '-' unavailable."
    )
    print(
        "CPU cores over short sample. PSI some % avg10. OOM = local events, kills = subtree victims since cgroup creation."
    )
    header = "boot recent live Δ anon file shmem kernel swap cores CPU% mem% IO% OOM kills".split()
    print(" ".join(f"{v:>6}" for v in header), "owner")
    for _, name, key, fields in sorted(rows, reverse=True):
        print(" ".join(f"{v:>6}" for v in fields), name)
        if args.owner:
            print(key[2])
            for title, group in zip(("boot", "recent"), owners[key], strict=False):
                parts = [
                    fmt(middle(group, "memory_" + field + "_bytes"), MIB)
                    for field in PARTS
                ]
                print(
                    f"{title} n={len(group)}",
                    " ".join(
                        f"{field}={value}"
                        for field, value in zip(PARTS, parts, strict=False)
                    ),
                )
    if not rows:
        print("No monitored owners in either window.")


if __name__ == "__main__":
    main()
