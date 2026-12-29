"""argparse entry + top-level orchestration."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from typing import Any

from sinnix_lib.ledger import utc_ts

from . import SCHEMA
from .joins import build_gateway_rows, build_workload_rows
from .render import render_human
from .sources.agent_gateway import collect_agent_gateway
from .sources.below import collect_below
from .sources.chrome import collect_chrome_io
from .sources.generation import collect_system_generation
from .sources.pressure import collect_blocked_tasks, collect_pressure
from .sources.storage import collect_storage, compiler_cache
from .sources.systemd import (
    collect_current_units,
    collect_resource_slices,
    collect_runtime_inventory,
    collect_systemd_units,
)
from .util import probe_timeout

DEFAULT_BEGIN = os.environ.get("SINNIX_OBSERVE_BEGIN", "10 min ago")
DEFAULT_DURATION = os.environ.get("SINNIX_OBSERVE_DURATION", "10 min")
DEFAULT_LIMIT = int(os.environ.get("SINNIX_OBSERVE_LIMIT", "10"))


def _report_header(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "generated_at": utc_ts(),
        "window": {"since": args.since, "duration": args.duration},
    }


def _sources(
    system_generation: dict[str, Any] | None = None,
    below: dict[str, Any] | None = None,
) -> dict[str, Any]:
    sources = {}
    if system_generation is not None:
        sources["system_generation"] = {
            "available": system_generation.get("available"),
            "status": system_generation.get("status"),
        }
    if below is not None:
        sources["below"] = {
            "available": below.get("available"),
            "gaps": below.get("gaps", []),
            "errors": below.get("errors", {}),
        }
    return sources


def _page(rows: list[dict[str, Any]], args: argparse.Namespace) -> dict[str, Any]:
    cursor = getattr(args, "cursor", 0)
    page_limit = getattr(args, "page_limit", None) or args.limit
    if cursor < 0:
        raise ValueError("cursor must be non-negative")
    if page_limit < 1:
        raise ValueError("page limit must be positive")
    selected = rows[cursor : cursor + page_limit]
    next_cursor = cursor + len(selected)
    return {
        "total": len(rows),
        "cursor": cursor,
        "next_cursor": next_cursor if next_cursor < len(rows) else None,
        "rows": selected,
    }


def _collect_sections(
    report: dict[str, Any],
    collectors: list[tuple[str, Any]],
    deadline: float | None,
) -> None:
    """Collect each section independently; one failing or late section
    leaves the others and is reported in `sections`."""
    report["sections"] = {}
    for key, collector in collectors:
        if probe_timeout(0, deadline) is None:
            report["sections"][key] = {
                "available": False,
                "observed_at": None,
                "degradation": "omitted: caller deadline reached",
            }
            continue
        try:
            report[key] = collector()
            if isinstance(report[key], dict) and report[key].get("available") is False:
                raise RuntimeError(
                    report[key].get("reason")
                    or ", ".join(report[key].get("gaps", []))
                    or "collector unavailable"
                )
            report["sections"][key] = {
                "available": True,
                "observed_at": utc_ts(),
                "degradation": None,
            }
        except Exception as error:
            report["sections"][key] = {
                "available": False,
                "observed_at": None,
                "degradation": str(error)[:240],
            }


def collect_report(args: argparse.Namespace) -> dict[str, Any]:
    section = getattr(args, "section", None)
    deadline = getattr(args, "deadline", None)
    header = _report_header(args) if section is not None else None
    report: dict[str, Any] = {}
    if section in {"current", "overview"}:
        if section == "current":
            _collect_sections(
                report,
                [
                    ("live_pressure", lambda: collect_pressure(args.offline)),
                    ("systemd_units", lambda: collect_current_units(args.offline)),
                    (
                        "runtime_inventory",
                        lambda: collect_runtime_inventory(args.offline),
                    ),
                ],
                deadline,
            )
        else:
            # Cheap current readings first; Below history is the optional
            # probe and gets only the time left before the caller's deadline.
            _collect_sections(
                report,
                [
                    ("live_pressure", lambda: collect_pressure(args.offline)),
                    ("system_generation", collect_system_generation),
                    ("storage", lambda: collect_storage(args.offline, deadline)),
                    (
                        "below",
                        lambda: collect_below(
                            args.since,
                            args.duration,
                            args.limit,
                            args.offline,
                            deadline,
                        ),
                    ),
                ],
                deadline,
            )
        return {**header, **report}

    def rows(values: list[dict[str, Any]]):
        return values if section is None else _page(values, args)

    if section in (None, "pressure"):
        report["live_pressure"] = collect_pressure(args.offline)
    if section in (None, "blocked_tasks"):
        report["blocked_tasks"] = rows(collect_blocked_tasks(args.offline))
    if section in (None, "storage"):
        report["storage"] = collect_storage(args.offline, deadline)
    if section == "compiler_cache":
        report["compiler_cache"] = (
            {"offline": True} if args.offline else compiler_cache()
        )
    if section in (None, "units"):
        report["systemd_units"] = rows(collect_systemd_units(args.offline))
    if section in (None, "slices"):
        report["resource_slices"] = rows(collect_resource_slices(args.offline))
    if section in (None, "browser", "workloads"):
        below = collect_below(
            args.since, args.duration, args.limit, args.offline, deadline
        )
        if section != "workloads":
            report["chrome_io"] = collect_chrome_io(args.offline, below, args.limit)
        if section is None:
            report["below"] = below
    if section in (None, "gateway"):
        report["agent_gateway"] = collect_agent_gateway(args.limit)
    if section in (None, "generation"):
        report["system_generation"] = collect_system_generation()
    if section in (None, "workloads"):
        units = (
            report["systemd_units"]
            if section is None
            else collect_systemd_units(args.offline)
        )
        gateway = (
            report["agent_gateway"]
            if section is None
            else collect_agent_gateway(args.limit)
        )
        workloads = build_workload_rows(units, below) + build_gateway_rows(
            gateway, below
        )
        report["sources"] = _sources(report.get("system_generation"), below)
        report["workload_rows"] = rows(workloads)
        report["gaps_summary"] = dict(
            Counter(gap for row in workloads for gap in row.get("gaps", []))
        )
    if section in (None, "runtime_inventory"):
        report["runtime_inventory"] = collect_runtime_inventory(args.offline)
    if not report:
        raise ValueError(f"unknown report section: {section}")
    return {**(header or _report_header(args)), **report}


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="sinnix-observe", description="Workstation observability report"
    )
    parser.add_argument("--format", choices=["human", "json"], default="human")
    parser.add_argument("--since", default=DEFAULT_BEGIN)
    parser.add_argument("--duration", default=DEFAULT_DURATION)
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    parser.add_argument("--cursor", type=int, default=0)
    parser.add_argument("--page-limit", type=int)
    parser.add_argument(
        "--section",
        choices=[
            "overview",
            "current",
            "generation",
            "pressure",
            "blocked_tasks",
            "storage",
            "compiler_cache",
            "units",
            "slices",
            "runtime_inventory",
            "gateway",
            "browser",
            "workloads",
        ],
        help="Collect one JSON report section without running unrelated collectors",
    )
    parser.add_argument(
        "--deadline",
        type=float,
        help="Unix time by which the caller needs the report; optional probes "
        "get only the time left and are reported as omitted when none is",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Skip live /proc/systemd/below collectors; useful for fixtures",
    )
    args = parser.parse_args(argv)
    if args.section is not None and args.format != "json":
        parser.error("--section requires --format json")
    if args.cursor < 0:
        parser.error("--cursor must be non-negative")
    if args.page_limit is not None and args.page_limit < 1:
        parser.error("--page-limit must be positive")
    if args.section is None and (args.cursor or args.page_limit is not None):
        parser.error("--cursor and --page-limit require --section")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    report = collect_report(args)
    if args.format == "json":
        json.dump(report, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(render_human(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
