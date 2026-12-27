"""Who holds the machine's memory: disjoint owners that add up to the total.

A program's memory is its anonymous pages in RAM plus those in swap. Swap is
zram, so a swapped page still costs RAM, at the compressed size. File cache
is left out of the owners because the kernel drops it on demand.
"""

import re
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from sinnix_lib.values import read_text

from . import collector, segments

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
    found = defaultdict(lambda: {"ram": 0, "swap": 0, "stalled": 0.0})
    for child in root.iterdir():
        if IGNORED.fullmatch(child.name) or not child.is_dir():
            continue
        if CONTAINERS.fullmatch(child.name):
            for name, value in holders(child).items():
                total = found[name]
                total["ram"] += value["ram"]
                total["swap"] += value["swap"]
                total["stalled"] = max(total["stalled"], value["stalled"])
            continue
        # A unit can end while it is read.
        anon = re.search(r"^anon (\d+)", read_text(child / "memory.stat") or "", re.M)
        if anon is None:
            continue
        total = found[owner(child.name)]
        total["ram"] += int(anon[1])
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
            "schema_version": collector.SCHEMA_VERSION,
            "label": name,
            "scope": SCOPE,
            "control_group": "",
            "memory_anon_bytes": value["ram"],
            "memory_swap_current_bytes": value["swap"],
        }
        for name, value in holders().items()
    ]


def earlier(database: Path, since: str) -> tuple[str | None, dict[str, int]]:
    """The first recorded ledger at or after `since`, by owner in bytes."""
    first: list[tuple[str, dict[str, int]]] = []

    def visit(db: sqlite3.Connection, _segment: str, _active: bool) -> None:
        row = db.execute(
            "SELECT min(observed_at) FROM cgroup_memory_sample"
            " WHERE scope=? AND observed_at>=?",
            (SCOPE, since),
        ).fetchone()
        if row[0] is not None:
            first.append(
                (
                    row[0],
                    {
                        label: anon + swap
                        for label, anon, swap in db.execute(
                            "SELECT label, memory_anon_bytes,"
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
    known = {
        name: [value["ram"], value["swap"], value["stalled"], old.get(name, 0)]
        for name, value in owners.items()
    }
    # An owner that is gone still explains part of the change.
    for name in old.keys() - known.keys():
        known[name] = [0, 0, 0.0, old[name]]
    rows, small = [], [0, 0, 0.0, 0]
    for name, value in known.items():
        if max(value[0] + value[1], value[3]) >= SMALL:
            rows.append((name, value))
        else:
            small = [
                small[0] + value[0],
                small[1] + value[1],
                max(small[2], value[2]),
                small[3] + value[3],
            ]
    rows.sort(key=lambda row: -(row[1][0] + row[1][1]))
    rows.append((f"Everything under {SMALL / GIB:.1f}", small))
    seen = [sum(value[i] for value in known.values()) for i in (0, 1)]

    def line(name: str, ram: float, swap: float, stalled: str, change: str) -> str:
        cost = ram + swap * ratio
        return (
            f"  {name:32}"
            + "".join(f"{v / GIB:9.1f}" for v in (ram + swap, ram, swap, cost))
            + f"{change:>9}{stalled:>9}"
        )

    lines.append("Programs, GiB")
    lines.append(
        f"  {'':32}{'total':>9}{'in RAM':>9}{'swapped':>9}{'frees':>9}"
        f"{'change':>9}{'stalled':>9}"
    )
    for name, (ram, swap, stalled, prior) in rows:
        change = f"{(ram + swap - prior) / GIB:+.1f}" if since else "-"
        lines.append(line(name, ram, swap, f"{stalled:.1f}%", change))
    lines.append(
        line(
            "Not in any group", mem["AnonPages"] - seen[0], swapped - seen[1], "", ""
        )
    )
    change = f"{(sum(seen) - sum(old.values())) / GIB:+.1f}" if since else "-"
    lines.append(line("Total", mem["AnonPages"], swapped, "", change))
    lines += [
        "",
        "frees: RAM returned if it exited, with swapped memory at its compressed size.",
        "stalled: time all its work waited for memory, last five minutes.",
        f"change: since {since}." if since else "change: nothing recorded yet.",
    ]
    return "\n".join(lines)


def report(database: Path, now: float) -> str:
    since = datetime.fromtimestamp(now - 86400, UTC).isoformat(timespec="seconds")
    stat = (read_text("/sys/block/zram0/mm_stat") or "0 0 0").split()
    return render(
        memory(), (int(stat[0]), int(stat[2])), holders(), earlier(database, since)
    )
