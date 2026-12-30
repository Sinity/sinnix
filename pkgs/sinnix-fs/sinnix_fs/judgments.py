"""Authored classifications and read-only reports, independent of inventory scans."""

import argparse
import fcntl
import json
import os
import stat
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from sinnix_lib.atomic import atomic_text_writer
from sinnix_lib.files import open_regular
from sinnix_lib.judgments import (
    JUDGMENT_FACETS,
    JUDGMENT_LIMIT_BYTES,
    ROLE_VOCABULARY,
    ROLE_VOCABULARY_VERSION,
    effective_role_audit,
    read_judgments,
    resolve_judgments,
    resolve_judgments_many,
    validate_role_decisions,
)


@contextmanager
def judgment_lock(index_dir: Path, mode: int):
    with open_regular(index_dir / "judgments.jsonl.lock", "a+") as lock:
        fcntl.flock(lock, mode)
        yield


def import_decisions(args: argparse.Namespace) -> int:
    incoming = read_judgments(args.observations)
    if incoming["issues"]:
        raise ValueError(f"invalid incoming definitions: {incoming['issues']}")
    role_issues = validate_role_decisions(incoming)
    if role_issues and not getattr(args, "allow_legacy_roles", False):
        raise ValueError(
            f"invalid incoming roles: {role_issues}; historical import requires explicit --allow-legacy-roles"
        )
    path = args.index_dir / "judgments.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with judgment_lock(args.index_dir, fcntl.LOCK_EX):
        existing = (
            read_judgments(path) if path.exists() else {"valid": [], "records": 0}
        )
        expected = getattr(args, "expected_sha256", None)
        if expected is not None and existing.get("sha256") != expected:
            raise ValueError(
                "judgment ledger changed since review; expected SHA-256 does not match"
            )
        seen = {entry["record_sha256"] for entry in existing["valid"]}
        additions = []
        for entry in incoming["valid"]:
            if entry["record_sha256"] not in seen:
                additions.append(entry["record"])
                seen.add(entry["record_sha256"])
        original = path.read_bytes().decode("utf-8") if path.exists() else ""
        appended = "".join(
            json.dumps(row, ensure_ascii=False) + "\n" for row in additions
        )
        text = (
            original
            + ("\n" if original and not original.endswith("\n") else "")
            + appended
        )
        if (
            len(text.encode()) > JUDGMENT_LIMIT_BYTES
            or existing["records"] + len(additions) > 25000
        ):
            raise ValueError("combined judgment ledger exceeds read bounds")
        if additions:
            with atomic_text_writer(path, fsync=True, mode=0o600) as handle:
                handle.write(text)
    print(
        json.dumps(
            {
                "added": len(additions),
                "records": existing["records"] + len(additions),
                "path": str(path),
                "materializations_refreshed": False,
            }
        )
    )
    return 0


def cmd_judgments(args: argparse.Namespace) -> int:
    if args.action == "vocabulary":
        print(
            json.dumps(
                {
                    "schema": ROLE_VOCABULARY_VERSION,
                    "field": "role",
                    "roles": ROLE_VOCABULARY,
                    "detail": "Retain source wording in each decision's detail and evidence; do not replace preservation constraints with role codes.",
                },
                indent=2,
            )
        )
        return 0
    if args.action == "import":
        return import_decisions(args)
    ledger = read_judgments(args.index_dir / "judgments.jsonl")
    provenance = {k: ledger[k] for k in ("path", "sha256", "records", "issues")}
    if args.action == "explain":
        fields = resolve_judgments(ledger, args.path)
        result = {
            "schema": "sinnix-fs-judgment-explanation-v1",
            "path": args.path,
            "ledger": provenance,
            "facets": {k: v for k, v in fields.items() if k in JUDGMENT_FACETS},
            "other_fields": {
                k: v for k, v in fields.items() if k not in JUDGMENT_FACETS
            },
            "scope": "Lexical path inheritance only; no path stat, symlink traversal, payload read, full digest or backup verification. Dates and methods describe the source decisions, not a new operator ruling.",
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if any(x["status"] == "ambiguous" for x in fields.values()) else 0
    if args.action == "audit":
        targets = sorted(
            {e["address"] for e in ledger["valid"] if e["kind"] == "prefix"}
        )
        locations = []
        if args.check_paths:
            for path in targets:
                try:
                    info = os.lstat(path)
                    state = "symlink" if stat.S_ISLNK(info.st_mode) else "present"
                except FileNotFoundError:
                    state = "missing"
                except OSError:
                    state = "unavailable"
                locations.append({"path": path, "status": state})
        modern = {
            e["address"]
            for e in ledger["valid"]
            if e["kind"] == "prefix" and e["record"]["field"] in JUDGMENT_FACETS
        }
        role_audit = effective_role_audit(ledger, sorted(modern))
        result = {
            "schema": "sinnix-fs-judgment-audit-v1",
            "ledger": provenance,
            "role_vocabulary": role_audit,
            "valid_records": len(ledger["valid"]),
            "prefix_targets": len(targets),
            "facet_targets": len(modern),
            "location_counts": dict(Counter(r["status"] for r in locations)),
            "locations": locations,
            "scope": "Definition audit only; missing historical targets are retained, not relocated or deleted. Path checks are opt-in and do not enumerate descendants.",
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return (
            1
            if ledger["issues"]
            or role_audit["noncanonical"]
            or role_audit["counts"].get("[ambiguous]", 0)
            or any(r["status"] in ("missing", "unavailable") for r in locations)
            else 0
        )
    return report(args, ledger)


def report(args: argparse.Namespace, ledger: dict) -> int:
    # A rebuildable Markdown projection of selected orthogonal collection facets.
    # Historical and non-facet fields remain in the canonical ledger, not erased.
    targets = sorted(
        {
            e["address"]
            for e in ledger["valid"]
            if e["kind"] == "prefix" and e["record"]["field"] in JUDGMENT_FACETS
        }
    )
    grouped = getattr(args, "group_by", "path") == "role"
    role_filter = getattr(args, "role", None)
    if getattr(args, "current_only", False):
        current = []
        for path in targets:
            try:
                Path(path).stat()
            except FileNotFoundError:
                continue
            current.append(path)
        targets = current
    fields_by_path = resolve_judgments_many(ledger, targets)
    missing_result = {"status": "not-recorded"}
    role_groups = {}
    if role_filter is not None:
        targets = [
            path
            for path in targets
            if fields_by_path[path].get("role", {}).get("status") == "known"
            and fields_by_path[path]["role"].get("value") == role_filter
        ]
    if grouped:

        def group_key(path):
            role = fields_by_path[path].get("role", missing_result)
            key = id(role)
            if key not in role_groups:
                role_groups[key] = (
                    str(role.get("value"))
                    if role.get("status") == "known"
                    else "unclassified"
                )
            return role_groups[key]

        targets.sort(key=lambda path: (group_key(path), path))

    def cell(value):
        return (
            str(value)
            .replace("\\", "\\\\")
            .replace("|", "\\|")
            .replace("\n", " ")
            .replace("\r", " ")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    shared_values, rendered_fields = {}, {}

    def value_cell(value):
        text = str(value)
        if len(text) <= 256:
            return cell(text)
        number = shared_values.setdefault(text, len(shared_values) + 1)
        return f"[value {number}](#facet-value-{number})"

    def field_cell(result, details=False):
        key = (id(result), details)
        if key not in rendered_fields:
            value = (
                "; ".join(result.get("details", []))
                if details
                else (
                    result.get("value", result["status"])
                    if result["status"] == "known"
                    else result["status"]
                )
            )
            rendered_fields[key] = value_cell(value)
        return rendered_fields[key]

    print("# Current collection facets\n")
    print(
        "Generated from the existing authored judgment ledger, not a second registry. Each value is an inherited, dated classification of the collection's role—not inspection of every member or proof of backup coverage. Unknown values block broader assumptions.\n"
    )
    print(
        f"Ledger: `{cell(ledger['path'])}`. Source SHA-256: `{ledger['sha256']}`. {len(targets)} explicitly described locations. {len(ledger['issues'])} invalid historical definitions excluded from resolution.\n"
    )
    print(
        f"Role vocabulary: `{ROLE_VOCABULARY_VERSION}`. Original role wording is retained as detail and in attributed history.\n"
    )

    def table_header():
        print(
            "| Location | Topic | Role | Maintenance owner | Preservation constraint | Role detail |"
        )
        print("|---|---|---|---|---|---|")

    if not grouped:
        table_header()
    last_group = None
    for path in targets:
        if grouped and group_key(path) != last_group:
            last_group = group_key(path)
            print("\n## " + value_cell(last_group) + "\n")
            print(
                cell(
                    ROLE_VOCABULARY.get(
                        last_group, "Noncanonical or unknown historical classification."
                    )
                )
                + "\n"
            )
            table_header()
        fields = fields_by_path[path]
        values = []
        for field in JUDGMENT_FACETS:
            values.append(field_cell(fields.get(field, missing_result)))
        details = field_cell(fields.get("role", missing_result), details=True)
        print("| " + cell(path) + " | " + " | ".join(values) + " | " + details + " |")
    if shared_values:
        print("\n## Shared long values\n")
        print(
            "Long facet values and role details are retained once here; table references carry the full text without repeating it for every descendant.\n"
        )
        for text, number in shared_values.items():
            print(
                f'<a id="facet-value-{number}"></a>\n\n### Value {number}\n\n{cell(text)}\n'
            )
    print(
        "\nUse `sinnix fs classify explain /absolute/path` for winning rule targets, dates, methods and evidence. A `preservation` classification never authorizes deletion. Native application state, workflow dependencies and independent backup evidence still control actual maintenance."
    )
    return 0


def register(sub) -> None:
    judgments = sub.add_parser(
        "classify",
        help="Read or import authored classifications without scanning or materializing",
    )
    judgments.add_argument(
        "--index-dir", type=Path, default=Path("/realm/state/fs-index")
    )
    actions = judgments.add_subparsers(dest="action", required=True)
    explain = actions.add_parser(
        "explain",
        help="Explain lexical path classification with evidence; no payload access",
    )
    explain.add_argument("path")
    audit = actions.add_parser(
        "audit", help="Audit definitions; explicitly request path checks"
    )
    audit.add_argument("--check-paths", action="store_true")
    report = actions.add_parser(
        "report", help="Print a rebuildable Markdown collection-facet view"
    )
    report.add_argument("--group-by", choices=["path", "role"], default="path")
    report.add_argument("--role", choices=sorted(ROLE_VOCABULARY))
    report.add_argument(
        "--current-only",
        action="store_true",
        help="Include existing locations only; retain historical ledger entries",
    )
    actions.add_parser(
        "vocabulary",
        help="Describe the controlled role codes and separate detail contract",
    )
    import_judgments = actions.add_parser(
        "import",
        help="Validate and append attributed JSONL definitions, retaining history",
    )
    import_judgments.add_argument("observations", type=Path)
    import_judgments.add_argument(
        "--allow-legacy-roles",
        action="store_true",
        help="Explicit historical import only; noncanonical roles remain audit findings",
    )
    import_judgments.add_argument(
        "--expected-sha256", help="Refuse if the existing ledger changed since review"
    )
    judgments.set_defaults(func=cmd_judgments)
