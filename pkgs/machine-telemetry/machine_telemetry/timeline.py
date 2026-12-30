"""Read the existing samples on demand, without sampling or maintaining another database."""

import os
from collections import defaultdict
from datetime import UTC, datetime
from statistics import median

from . import segments

PAGE_MIB = os.sysconf("SC_PAGE_SIZE") / 2**20
COUNTERS = {
    "vmstat_pswpin": PAGE_MIB,
    "vmstat_pswpout": PAGE_MIB,
    "cpu_psi_some_total_us": 1e-4,
    "memory_psi_full_total_us": 1e-4,
    "io_psi_full_total_us": 1e-4,
}
FIELDS = [
    "observed_at",
    "boot_id",
    "interval_s",
    "mem_used_mb",
    "mem_shmem_mb",
    "swap_used_mb",
    "zram_mem_used_mb",
    *COUNTERS,
]


def rates(rows):
    """Time-weighted rates for comparable pairs. A missing counter is not zero."""
    elapsed, changes = defaultdict(float), defaultdict(float)
    gaps = 0
    for a, b in zip(rows, rows[1:], strict=False):
        dt = b["t"] - a["t"]
        if (
            not a["boot_id"]
            or b["boot_id"] != a["boot_id"]
            or not 0 < dt <= 3 * max(a["interval_s"], b["interval_s"])
        ):
            gaps += 1
            continue
        for key in COUNTERS:
            if a[key] is not None and b[key] is not None and b[key] >= a[key]:
                changes[key] += b[key] - a[key]
                elapsed[key] += dt
    return [
        changes[k] * factor / elapsed[k] if elapsed[k] else None
        for k, factor in COUNTERS.items()
    ], gaps


def report(database, now, hours):
    width = 300 if hours <= 6 else 3600
    bounds = tuple(
        datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds")
        for t in (now - hours * 3600, now + 1)
    )
    groups = defaultdict(list)

    def visit(db, _segment, _active):
        columns = {r[1] for r in db.execute("PRAGMA table_info(metric_sample)")}
        fields = ", ".join(
            key if key in columns else f"NULL AS {key}" for key in FIELDS
        )
        query = (
            f"SELECT {fields} FROM metric_sample WHERE observed_at>=? "
            "AND observed_at<? ORDER BY observed_at"
        )
        for record in db.execute(query, bounds):
            row = dict(record)
            row["t"] = datetime.fromisoformat(row["observed_at"]).timestamp()
            groups[int(row["t"] // width), row["boot_id"] or "?"].append(row)

    segments.visit_history(database, visit)
    # Only look up process samples at each peak. Retain neither paths nor arguments.
    peaks = {
        key: max(
            rows, key=lambda x: x["mem_used_mb"] if x["mem_used_mb"] is not None else -1
        )
        for key, rows in groups.items()
    }
    names = {}

    def owners(db, _segment, _active):
        fields = {r[1] for r in db.execute("PRAGMA table_info(process_memory_sample)")}
        if not {"pss_anon_kb", "pss_shmem_kb", "boot_id"} <= fields:
            return
        for key, peak in peaks.items():
            value = db.execute(
                "SELECT comm, sum(pss_anon_kb + pss_shmem_kb) AS cost FROM process_memory_sample "
                "WHERE observed_at=? AND boot_id=? GROUP BY comm ORDER BY cost DESC LIMIT 1",
                (peak["observed_at"], peak["boot_id"]),
            ).fetchone()
            if value and value[1] is not None:
                names[key] = f"{value[0]} {value[1] / 2**20:.1f}"

    if peaks:
        segments.visit_history(database, owners)

    def fmt(x):
        return f"{x:6.2f}" if x is not None else "     -"

    lines = [
        f"Local time, {width // 60} min buckets by boot. RAM GiB = total minus available.",
        "Median RAM and sample peak. Shared, swap, physical zram and largest sampled process group at peak (GiB).",
        "Swap in/out MiB/s. CPU some, memory and I/O full stall percentages. Gaps exclude long or broken pairs.",
        "Start       Boot     N gaps    med    max     peak    shm   swap   zram     in    out    CPU    mem    I/O  comm anon+shared PSS",
    ]
    for key in sorted(groups):
        rows = sorted(groups[key], key=lambda row: row["t"])
        peak = peaks[key]
        used = [row["mem_used_mb"] for row in rows if row["mem_used_mb"] is not None]
        rates_, gaps = rates(rows)
        start = datetime.fromtimestamp(key[0] * width)
        when = datetime.fromtimestamp(peak["t"])
        sizes = [
            peak[name] for name in ("mem_shmem_mb", "swap_used_mb", "zram_mem_used_mb")
        ]
        lines.append(
            f"{start:%m-%d %H:%M} {key[1][:5]:5} {len(rows):4d} {gaps:4d} "
            f"{fmt(median(used) / 1024 if used else None)} {fmt(max(used) / 1024 if used else None)} "
            f"{when:%H:%M:%S} "
            + " ".join(fmt(x / 1024 if x is not None else None) for x in sizes)
            + " "
            + " ".join(map(fmt, rates_))
            + "  "
            + names.get(key, "-")
        )
    if not groups:
        lines.append("No metric samples in the requested period.")
    return "\n".join(lines)
