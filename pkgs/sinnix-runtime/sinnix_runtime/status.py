"""`sinnix status` -- one-call system status for agents.

Thin, read-only composition over sources that are already authoritative
elsewhere: systemd's failed units in both managers, the health sweep's
state in /var/lib/sinnix/health-state.json, and this repo's Beads workspace, resolved
from the caller's CWD. No new state -- a source that is unreachable renders as
one "unavailable" line rather than a traceback.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from sinnix_lib.atomic_json import read_json
from sinnix_lib.ledger import utc_ts

from .health import current_state, delivery_path

SCHEMA = "sinnix-status-v1"

SYSTEMCTL_TIMEOUT = 3.0
BD_TIMEOUT = 8.0
BD_HEAD_LIMIT = 5
TITLE_MAX = 88
MANAGERS = ("system", "user")


def _failed_units_of(
    manager: str, runner: Callable[..., subprocess.CompletedProcess]
) -> list[dict[str, Any]] | None:
    argv = ["systemctl", *(["--user"] if manager == "user" else [])]
    argv += ["list-units", "--all", "--state=failed", "--output=json", "--no-pager"]
    try:
        result = runner(
            argv,
            capture_output=True,
            text=True,
            timeout=SYSTEMCTL_TIMEOUT,
            check=False,
        )
        rows = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
    if not isinstance(rows, list):
        return None
    return [
        {
            "unit": row.get("unit"),
            "manager": manager,
            "active_state": row.get("active"),
            "sub_state": row.get("sub"),
        }
        for row in rows
        if isinstance(row, dict) and row.get("active") == "failed"
    ]


def list_failed_units(
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, Any]:
    """Failed units per manager. The two managers are independent, so they
    are read concurrently and share one deadline; a manager that did not
    answer is listed in `missing`, never read as having no failures."""
    with ThreadPoolExecutor(max_workers=len(MANAGERS)) as pool:
        answers = dict(
            zip(
                MANAGERS,
                pool.map(lambda manager: _failed_units_of(manager, runner), MANAGERS),
                strict=True,
            )
        )
    return {
        "missing": [manager for manager, rows in answers.items() if rows is None],
        "units": [unit for rows in answers.values() for unit in rows or []],
    }


# Lane statuses that mean something is wrong now, as opposed to "unknown"
# (not yet sampled) or "healthy".
FAILING_LANE_STATUSES = frozenset({"failed", "stale", "degraded", "stuck", "error"})


def failing_lanes(freshness: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        row
        for row in freshness.get("non_healthy") or []
        if row.get("status") in FAILING_LANE_STATUSES
    ]


def desktop_delivery(path: Path | None = None) -> dict[str, Any]:
    value = read_json(path or delivery_path(), {})
    return value if isinstance(value, dict) else {}


def system_verdict(
    units: list[dict[str, Any]],
    lanes: list[dict[str, Any]] | None = None,
    missing: list[str] | tuple[str, ...] = (),
) -> tuple[str, str]:
    """(status, one-line summary) -- the three-second read. A manager that
    did not answer makes the verdict partial, never healthy."""
    failed = [u for u in units if u.get("active_state") == "failed"]
    problems: list[str] = []
    if failed:
        names = ", ".join(str(u["unit"]) for u in failed[:3])
        problems.append(
            f"{len(failed)} unit{'s' if len(failed) != 1 else ''} failed ({names})"
        )
    if lanes:
        names = ", ".join(str(row["key"]) for row in lanes[:3])
        problems.append(
            f"{len(lanes)} health lane{'s' if len(lanes) != 1 else ''} failing ({names})"
        )
    unread = (
        f"The {' and '.join(missing)} systemd manager"
        f"{'s' if len(missing) != 1 else ''} did not answer; "
        "failed units there are unknown."
        if missing
        else ""
    )
    if problems:
        summary = "Needs attention: " + "; ".join(problems) + "."
        return "attention", f"{summary} {unread}".strip()
    if missing:
        return ("unavailable" if len(missing) == len(MANAGERS) else "partial"), unread
    return "healthy", "The system is healthy."


def _since(value: Any) -> str | None:
    """The state's epoch `since`, in the ledger's UTC grammar."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(value))


def capture_freshness(keys: dict[str, Any] | None) -> dict[str, Any]:
    """Counts plus the non-healthy list from the health sweep's state
    (capture/payload/publisher/service/mount keys alike)."""
    if not isinstance(keys, dict) or not keys:
        return {"available": False}
    non_healthy = sorted(
        (
            {
                "key": key,
                "status": value.get("status"),
                "since": _since(value.get("since")),
            }
            for key, value in keys.items()
            if isinstance(value, dict) and value.get("status") not in (None, "healthy")
        ),
        key=lambda row: row["key"],
    )
    return {
        "available": True,
        "total": len(keys),
        "healthy": len(keys) - len(non_healthy),
        "non_healthy": non_healthy,
    }


def bd_ready_head(
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    limit: int = BD_HEAD_LIMIT,
    timeout: float = BD_TIMEOUT,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, Any]:
    """Head of `bd ready --json`. `{"available": False}` on any failure --
    no resolvable workspace, `bd` missing, a timeout, malformed output --
    which is deliberately indistinguishable at this layer: every one of
    those means "nothing to show", never a traceback."""
    try:
        result = runner(
            ["bd", "ready", "--json"],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"available": False}
    if result.returncode != 0:
        return {"available": False}
    try:
        items = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {"available": False}
    if not isinstance(items, list):
        return {"available": False}
    head = [
        {
            "id": item.get("id"),
            "title": item.get("title"),
            "priority": item.get("priority"),
        }
        for item in items[:limit]
        if isinstance(item, dict)
    ]
    return {"available": True, "total": len(items), "ready": head}


def stored_state(
    read_health: Callable[[], dict[str, Any]] = current_state,
    read_delivery: Callable[[], dict[str, Any]] = desktop_delivery,
) -> dict[str, Any]:
    """What the health sweep and the notifier already recorded."""
    return {
        "schema": SCHEMA,
        "generated_at": utc_ts(),
        "desktop_delivery": read_delivery(),
        "capture_freshness": capture_freshness(read_health()),
    }


def add_systemd(
    data: dict[str, Any],
    list_units: Callable[[], dict[str, Any]] = list_failed_units,
) -> dict[str, Any]:
    read = list_units()
    status, summary = system_verdict(
        read["units"], failing_lanes(data["capture_freshness"]), read["missing"]
    )
    data["system"] = {
        "status": status,
        "summary": summary,
        "missing_managers": read["missing"],
        "failed_units": [u for u in read["units"] if u["active_state"] == "failed"],
    }
    return data


def compose(
    *,
    list_units: Callable[[], dict[str, Any]] = list_failed_units,
    read_health: Callable[[], dict[str, Any]] = current_state,
    bd_head: Callable[[], dict[str, Any]] = bd_ready_head,
    read_delivery: Callable[[], dict[str, Any]] = desktop_delivery,
) -> dict[str, Any]:
    data = add_systemd(stored_state(read_health, read_delivery), list_units)
    data["beads"] = bd_head()
    return data


def _truncate(text: Any, width: int = TITLE_MAX) -> str:
    text = str(text)
    return text if len(text) <= width else text[: width - 1] + "…"


def render_human(data: dict[str, Any]) -> str:
    lines: list[str] = []
    system = data.get("system") or {}
    lines.append(f"sinnix status — {data.get('generated_at', '?')}")
    lines.append("")
    delivery = data.get("desktop_delivery") or {}
    if delivery.get("status") == "failed":
        lines.append(
            "Desktop notices are not being delivered (last attempt failed at "
            f"{delivery.get('at', '?')}: notify-send missing or no session bus)."
        )
        lines.append("")
    lines.append(str(system.get("summary", "system status unknown")))
    for unit in system.get("failed_units") or []:
        lines.append(f"  FAILED      {unit.get('unit')} ({unit.get('manager')})")
    freshness = data.get("capture_freshness") or {}
    if freshness.get("available"):
        lines.append("")
        lines.append(
            f"Capture/health lanes: {freshness['healthy']}/{freshness['total']} healthy"
        )
        for row in freshness.get("non_healthy", []):
            since = f" since {row['since']}" if row.get("since") else ""
            lines.append(f"  - {row['key']} — {row['status']}{since}")
    else:
        lines.append("")
        lines.append("Capture/health lanes: unavailable")

    beads = data.get("beads") or {}
    if beads.get("available"):
        lines.append("")
        lines.append(f"Beads ready ({len(beads['ready'])} of {beads['total']}):")
        for item in beads["ready"]:
            lines.append(f"  - {item['id']}  {_truncate(item['title'])}")

    return "\n".join(lines) + "\n"


ATTENTION_HEADER = "Machine needs attention (`sinnix status` for detail):"


def stored_attention_lines(data: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    delivery = data.get("desktop_delivery") or {}
    if delivery.get("status") == "failed":
        lines.append(
            f"- desktop notices failing since {delivery.get('at', '?')} "
            "(alerts are not reaching the operator)"
        )
    for row in failing_lanes(data.get("capture_freshness") or {}):
        since = f" (since {row['since']})" if row.get("since") else ""
        lines.append(f"- health lane {row['status']}: {row['key']}{since}")
    return lines


def systemd_attention_lines(data: dict[str, Any]) -> list[str]:
    system = data.get("system") or {}
    lines = [
        f"- unit failed: {unit.get('unit')} ({unit.get('manager')})"
        for unit in system.get("failed_units") or []
    ]
    lines.extend(
        f"- systemd {manager} manager did not answer; its failed units are unknown"
        for manager in system.get("missing_managers") or []
    )
    return lines


def render_attention(data: dict[str, Any]) -> str:
    """The machine part of the session-start context: only what needs
    attention, one line each; empty when the machine is healthy."""
    lines = stored_attention_lines(data) + systemd_attention_lines(data)
    return "\n".join([ATTENTION_HEADER, *lines]) + "\n" if lines else ""


def _write_attention(lines: list[str], header_written: bool) -> bool:
    if not lines:
        return header_written
    if not header_written:
        sys.stdout.write(ATTENTION_HEADER + "\n")
    sys.stdout.write("\n".join(lines) + "\n")
    sys.stdout.flush()
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sinnix status")
    parser.add_argument(
        "--json", action="store_true", help="Emit the composed document as JSON."
    )
    parser.add_argument(
        "--attention",
        action="store_true",
        help=(
            "Print only what needs attention, one line each (the session-start "
            "context); silent when the machine is healthy."
        ),
    )
    args = parser.parse_args(argv)

    if args.attention:
        # Recorded evidence is written first, so a caller that stops waiting
        # for systemd still has it.
        data = stored_state(current_state, desktop_delivery)
        written = _write_attention(stored_attention_lines(data), False)
        add_systemd(data, list_failed_units)
        _write_attention(systemd_attention_lines(data), written)
        return 0

    data = compose()
    if args.json:
        print(json.dumps(data, sort_keys=True))
    else:
        sys.stdout.write(render_human(data))
    return 0
