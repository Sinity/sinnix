"""Who holds the machine's memory: disjoint owners that add up to the total.

A program's memory is its anonymous and shared pages in RAM plus swap. Swap is
zram, so a swapped page still costs RAM, at the compressed size. File cache
is left out of the owners because the kernel drops it on demand.
"""

import re
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from sinnix_lib.values import read_text

from . import collector, segments, store

CGROUPS = Path("/sys/fs/cgroup")
GIB = 1024**3
SCOPE = "ledger"
SMALL = GIB // 5
# These only group others, so their members are the owners.
CONTAINERS = re.compile(
    r"(system|user|user-\d+|app|app-graphical|agent)\.slice|user@\d+\.service"
)
IGNORED = re.compile(r".*\.(mount|socket|swap)")
NAMES = [
    (re.compile(pattern), name)
    for pattern, name in (
        (r"polylogue-live", "Polylogue daemon"),
        (r"agent-cli", "Agent sessions"),
        (r"agent-tool", "Agent commands and MCP servers"),
        (r"agent-ctl", "Agent jobs"),
        (r"agent-service|sinnix-agent-gateway", "Agent services"),
        (r"sccache", "Compiler cache"),
        (r"nix(-daemon|-build)?\.", "Nix builds"),
        (r"sinex", "Sinex"),
        (r"postgresql", "PostgreSQL"),
        (r"beads-", "Beads databases"),
        (r".*google.?chrome", "Chrome"),
        (r".*(chatgpt|org\.chromium)", "ChatGPT app"),
        (r".*kitty|tmux-spawn", "Terminals"),
        (r"(session|desktop)\.", "Desktop"),
        (r"background\.|sinnix-(capture|audio)|activitywatch", "Capture services"),
    )
]


def owner(unit: str) -> str:
    unit = re.sub(r"\\x([0-9a-f]{2})", lambda m: chr(int(m[1], 16)), unit)
    for pattern, name in NAMES:
        if pattern.match(unit.lower()):
            return name
    unit = re.sub(r"\.(service|scope|slice)$", "", unit).removeprefix("app-")
    return re.sub(r"([-@][0-9a-f-]*\d[0-9a-f-]*)+$", "", unit) or unit


def holders(root: Path = CGROUPS) -> dict[str, dict[str, float]]:
    """Memory in bytes and the last five minutes' full memory stall by owner."""
    found = defaultdict(lambda: {"ram": 0, "shared": 0, "swap": 0, "stalled": 0.0})
    for child in root.iterdir():
        if IGNORED.fullmatch(child.name) or not child.is_dir():
            continue
        if CONTAINERS.fullmatch(child.name):
            for name, value in holders(child).items():
                total = found[name]
                total["ram"] += value["ram"]
                total["shared"] += value["shared"]
                total["swap"] += value["swap"]
                total["stalled"] = max(total["stalled"], value["stalled"])
            continue
        # A unit can end while it is read.
        stat = read_text(child / "memory.stat") or ""
        anon = re.search(r"^anon (\d+)", stat, re.M)
        shared = re.search(r"^shmem (\d+)", stat, re.M)
        if anon is None:
            continue
        total = found[owner(child.name)]
        total["ram"] += int(anon[1])
        total["shared"] += int(shared[1]) if shared else 0
        total["swap"] += int(read_text(child / "memory.swap.current") or 0)
        stalled = collector.parse_psi(str(child / "memory.pressure")).get("full_avg300")
        total["stalled"] = max(total["stalled"], stalled or 0.0)
    return dict(found)


def samples(observed_at: str, host: str, boot_id: str | None) -> list[dict]:
    """The owners as rows of the collector's cgroup memory table."""
    columns = dict.fromkeys(
        collector.cgroup_memory_sample(
            observed_at, host, boot_id, label="", scope="", control_group="/"
        )
        or {}
    )
    return [
        columns
        | {
            "observed_at": observed_at,
            "host": host,
            "boot_id": boot_id,
            "schema_version": store.SCHEMA_VERSION,
            "label": name,
            "scope": SCOPE,
            "control_group": "",
            "memory_anon_bytes": value["ram"],
            "memory_shmem_bytes": value["shared"],
            "memory_swap_current_bytes": value["swap"],
        }
        for name, value in holders().items()
    ]


def earlier(database: Path, since: str) -> tuple[str | None, dict[str, int]]:
    """First ledger with comparable shared charges at or after `since`, by owner in bytes."""
    first: list[tuple[str, dict[str, int]]] = []

    def visit(db: sqlite3.Connection, _segment: str, _active: bool) -> None:
        row = db.execute(
            "SELECT min(observed_at) FROM cgroup_memory_sample"
            " WHERE scope=? AND observed_at>=? AND memory_shmem_bytes IS NOT NULL",
            (SCOPE, since),
        ).fetchone()
        if row[0] is not None:
            first.append(
                (
                    row[0],
                    {
                        label: anon + shared + swap
                        for label, anon, shared, swap in db.execute(
                            "SELECT label, memory_anon_bytes, memory_shmem_bytes,"
                            " memory_swap_current_bytes FROM cgroup_memory_sample"
                            " WHERE scope=? AND observed_at=?",
                            (SCOPE, row[0]),
                        )
                    },
                )
            )

    segments.visit_history(database, visit)
    return min(first, key=lambda item: item[0], default=(None, {}))


def memory() -> dict[str, int]:
    return {
        key: int(value) * 1024
        for key, value in re.findall(
            r"^(\w+):\s+(\d+)", read_text("/proc/meminfo") or "", re.M
        )
    }


def render(
    mem: dict[str, int],
    zram: tuple[int, int],
    owners: dict[str, dict[str, float]],
    before: tuple[str | None, dict[str, int]],
) -> str:
    original, compressed = zram
    ratio = compressed / original if original else 1.0
    kernel = sum(
        mem.get(key, 0) for key in ("SUnreclaim", "KernelStack", "PageTables", "Percpu")
    )
    cache = mem["Cached"] + mem["Buffers"] + mem["SReclaimable"] - mem["Shmem"]
    parts = [
        ("Programs", mem["AnonPages"]),
        ("Swapped memory, compressed in RAM", compressed),
        ("Shared memory and in-memory files", mem["Shmem"]),
        ("Kernel", kernel),
        ("File cache, given back on demand", cache),
        ("Free", mem["MemFree"]),
    ]
    rest = mem["MemTotal"] - sum(value for _, value in parts)
    parts.insert(4, ("Not attributed by the kernel", rest))
    lines = ["RAM, GiB"]
    lines += [f"  {name:36}{value / GIB:6.1f}" for name, value in parts]
    lines += [f"  {'Total':36}{mem['MemTotal'] / GIB:6.1f}", ""]

    since, old = before
    swapped = mem["SwapTotal"] - mem["SwapFree"]
    current = {
        name: (v["ram"], v["shared"], v["swap"], v["stalled"])
        for name, v in owners.items()
    }
    for name in old:
        current.setdefault(name, (0, 0, 0, 0.0))

    def totals(names):
        return (
            *(sum(current[name][i] for name in names) for i in range(3)),
            max((current[name][3] for name in names), default=0.0),
            sum(old.get(name, 0) for name in names),
        )

    rows, small = [], []
    for name, value in current.items():
        if max(sum(value[:3]), old.get(name, 0)) >= SMALL:
            rows.append((name, (*value, old.get(name, 0))))
        else:
            small.append(name)
    rows.sort(key=lambda row: -sum(row[1][:3]))
    rows.append((f"Everything under {SMALL / GIB:.1f}", totals(small)))
    seen = totals(current)
    host = mem["AnonPages"], mem["Shmem"], swapped
    rows.append(
        ("Not in any group", (*(host[i] - seen[i] for i in range(3)), None, None))
    )
    rows.append(("Total", (*host, None, None)))
    lines.append("Programs, GiB")
    columns = ("total", "anon", "shared", "swapped", "est RAM", "change", "stalled")
    lines.append(" " * 34 + "".join(f"{key:>9}" for key in columns))
    for name, (ram, shared, swap, stalled, prior) in rows:
        footprint = ram + shared + swap
        values = (footprint, ram, shared, swap, ram + shared + swap * ratio)
        change = "-"
        if since and prior is not None:
            change = f"{(footprint - prior) / GIB:+.1f}"
        stall = f"{stalled:.1f}%" if stalled is not None else ""
        lines.append(
            f"  {name:32}"
            + "".join(f"{v / GIB:9.1f}" for v in values)
            + f"{change:>9}{stall:>9}"
        )
    lines += [
        "",
        "Shared pages are charged once. Est RAM uses the host zram ratio for all owners.",
        "Stalled is time all work waited for memory over the last five minutes.",
        f"Change since {since}." if since else "No comparable ledger yet.",
    ]
    return "\n".join(lines)


def report(database: Path, now: float) -> str:
    since = datetime.fromtimestamp(now - 86400, UTC).isoformat(timespec="seconds")
    stat = (read_text("/sys/block/zram0/mm_stat") or "0 0 0").split()
    return render(
        memory(), (int(stat[0]), int(stat[2])), holders(), earlier(database, since)
    )
