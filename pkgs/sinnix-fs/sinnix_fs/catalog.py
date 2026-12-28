#!/usr/bin/env python3

"""Maintain attributed file observations and their location history.

The catalog is deliberately metadata-only: importing an observation never
hashes a file or changes the file system.  Paths are checked and stat'ed so a
catalog cannot silently point at a different object after replacement.
"""

from __future__ import annotations

import argparse
import copy
import datetime as _dt
import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import string
import subprocess
import sys
import uuid
from collections import Counter
from itertools import chain
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

from sinnix_lib.atomic import atomic_publish
from sinnix_lib.catalog_paths import normalized, relocate_path, resolve_historical_path
from sinnix_lib.files import NotRegularFile, read_regular_bytes, read_regular_text
from sinnix_lib.mounts import has_mounted_ancestor, read_mountpoints
from sinnix_lib.note_links import prose_mask

from sinnix_fs.catalog_page import render

SCHEMA_VERSION = 1
REQUIRED_INSPECTION = ("method", "scope", "basis")
COVERAGE_STATES = (
    "sampled",
    "metadata_only",
    "complete",
    "native_boundary",
    "unavailable",
)


class CatalogError(ValueError):
    pass


def entry_exists(path: Path) -> bool:
    """Only a confirmed missing entry proves absence, including broken links."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise CatalogError(
            f"cannot establish path presence: {path}: {error}"
        ) from error
    return True


def fail(message: str) -> int:
    display = json.dumps(message, ensure_ascii=True) if sys.stderr.isatty() else message
    print(f"sinnix fs catalog: {display}", file=sys.stderr)
    return 2


def now() -> str:
    return (
        _dt.datetime.now(_dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def read_json(path: Path) -> Any:
    try:
        return json.loads(read_regular_text(path))
    except FileNotFoundError as error:
        raise CatalogError(f"catalog does not exist: {path}") from error
    except (OSError, ValueError) as e:
        raise CatalogError(f"cannot read JSON {path}: {e}") from e


def identity(path: Path) -> dict[str, Any]:
    try:
        s = path.stat()
    except OSError as e:
        raise CatalogError(
            f"current_path does not exist or is inaccessible: {path}: {e}"
        ) from e
    observed = {
        "device": s.st_dev,
        "inode": s.st_ino,
        "size": s.st_size,
        "mtime_ns": s.st_mtime_ns,
        "mode": stat.S_IMODE(s.st_mode),
    }
    try:
        mount = subprocess.run(
            ["findmnt", "-T", str(path), "-n", "-o", "FSTYPE,UUID"],
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        fields = mount.stdout.split()
        if mount.returncode == 0 and len(fields) == 2:
            observed["filesystem_uuid"] = fields[1]
            if fields[0] == "btrfs":
                subvolume = subprocess.run(
                    ["btrfs", "inspect-internal", "rootid", str(path)],
                    text=True,
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                if subvolume.returncode == 0 and subvolume.stdout.strip().isdigit():
                    observed["btrfs_subvolume_id"] = int(subvolume.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return observed


def identity_differences(
    a: dict, b: dict, kind: str = "file", *, include_device: bool = False
) -> dict:
    """Compare recorded observations; missing evidence never verifies identity."""
    stable = ("filesystem_uuid", "btrfs_subvolume_id")
    complete_stable = all(
        a.get(key) is not None and b.get(key) is not None for key in stable
    )
    keys = ["inode"] if kind == "collection" else ["inode", "size", "mtime_ns", "mode"]
    if include_device or not complete_stable:
        keys.insert(0, "device")
    # Newly available fields are observations, not retrospective requirements
    # on legacy records. Previously recorded fields must still be observed.
    keys.extend(key for key in stable if key in a)
    return {
        key: {"recorded": a.get(key), "observed": b.get(key)}
        for key in keys
        if a.get(key) is None or b.get(key) is None or a[key] != b[key]
    }


def same_identity(a: Any, b: Any, kind: str = "file") -> bool:
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    return not identity_differences(a, b, kind)


def location_identity(asset: dict[str, Any]) -> dict[str, Any]:
    """Latest reviewed identity at this address, separate from older inspections."""
    for observation in chain(
        (asset.get("current_location"),),
        reversed(asset.get("location_observations", [])),
    ):
        if (
            isinstance(observation, dict)
            and observation.get("path") == asset["current_path"]
            and isinstance(observation.get("identity"), dict)
        ):
            return observation["identity"]
    return asset["identity"]


def record_location(asset: dict[str, Any], observation: dict[str, Any]) -> None:
    asset.setdefault("location_observations", []).append(observation)
    asset["current_location"] = observation
    asset["location_status"] = observation["status"]


def record_relocated_location(
    asset: dict[str, Any], source: str, actual: dict[str, Any]
) -> None:
    record_location(
        asset,
        {
            "observed_at": now(),
            "actor": "sinnix-file-catalog",
            "action": "relocation",
            "path": asset["current_path"],
            "source": source,
            "status": "available",
            "identity": actual,
            "basis": "Destination matches the reviewed filesystem identity after external rename.",
            "reason": "Verified relocation",
            "content_continuity": "unverified",
        },
    )


def check_path_kind(path: Path, kind: str) -> None:
    try:
        mode = path.stat().st_mode
        if kind == "collection" and not stat.S_ISDIR(mode):
            raise CatalogError(f"collection current_path is not a directory: {path}")
        if kind == "file" and not stat.S_ISREG(mode):
            raise CatalogError(f"file current_path is not a regular file: {path}")
    except OSError as e:
        raise CatalogError(f"cannot inspect current_path {path}: {e}") from e


def check_inspection(item: Any) -> None:
    if not isinstance(item, dict):
        raise CatalogError("inspection must be an object")
    for key in REQUIRED_INSPECTION:
        if not isinstance(item.get(key), str) or not item[key].strip():
            raise CatalogError(f"inspection requires nonempty {key}")


def check_coverage(value: Any) -> None:
    if not isinstance(value, dict) or value.get("status") not in COVERAGE_STATES:
        raise CatalogError("coverage requires an explicit inspection status")
    if "discovered_count" not in value:
        raise CatalogError("coverage requires discovered_count; use null for unknown")
    for key in ("scope", "unit"):
        if not isinstance(value.get(key), str) or not value[key].strip():
            raise CatalogError(f"coverage requires nonempty {key}")
    for key in ("discovered_count", "inspected_count"):
        count = value.get(key)
        if key == "discovered_count" and count is None:
            continue
        if type(count) is not int or count < 0:
            raise CatalogError(f"coverage requires nonnegative {key}")
    discovered, inspected = value.get("discovered_count"), value["inspected_count"]
    if discovered is not None and inspected > discovered:
        raise CatalogError("coverage inspected_count exceeds discovered_count")
    if value["status"] == "complete" and (
        discovered is None or inspected != discovered
    ):
        raise CatalogError(
            "complete coverage requires an explicit, fully inspected denominator"
        )
    if not isinstance(value.get("exclusions", []), list) or not all(
        isinstance(item, str) for item in value.get("exclusions", [])
    ):
        raise CatalogError("coverage exclusions must be strings")


def check_asset(
    asset: Any, *, require_path: bool = True, require_identity: bool = True
) -> None:
    if not isinstance(asset, dict):
        raise CatalogError("asset must be an object")
    for key in ("id", "kind", "current_path", "title", "description"):
        if not isinstance(asset.get(key), str) or not asset[key].strip():
            raise CatalogError(f"asset requires nonempty {key}")
    if asset["kind"] not in ("file", "collection"):
        raise CatalogError("asset kind must be file or collection")
    if require_identity and not isinstance(asset.get("identity"), dict):
        raise CatalogError("asset requires identity object")
    if isinstance(asset.get("identity"), dict):
        for key in ("device", "inode", "size", "mtime_ns", "mode"):
            if not isinstance(asset["identity"].get(key), int):
                raise CatalogError(f"identity requires integer {key}")
        if "sha256" in asset["identity"]:
            digest = asset["identity"]["sha256"]
            if (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(c not in "0123456789abcdefABCDEF" for c in digest)
            ):
                raise CatalogError(
                    "identity sha256 must contain exactly 64 hexadecimal characters"
                )
    try:
        parsed_id = uuid.UUID(asset["id"])
    except (ValueError, AttributeError):
        raise CatalogError(f"asset id is not a UUID: {asset.get('id')}") from None
    if str(parsed_id) != asset["id"]:
        raise CatalogError(f"asset id is not canonical UUID: {asset['id']}")
    for key in ("previous_paths", "tags", "inspections", "uncertainties", "relations"):
        if not isinstance(asset.get(key, []), list):
            raise CatalogError(f"asset {key} must be a list")
    try:
        normalized(asset["current_path"])
    except ValueError as exc:
        raise CatalogError(
            f"current_path must be a normalized absolute path: {exc}"
        ) from exc
    for previous in asset.get("previous_paths", []):
        try:
            normalized(previous)
        except ValueError as exc:
            raise CatalogError(
                f"previous_paths must contain normalized absolute paths: {exc}"
            ) from exc
    if not asset.get("inspections"):
        raise CatalogError("asset requires at least one inspection")
    if not all(isinstance(tag, str) for tag in asset.get("tags", [])):
        raise CatalogError("tags must contain strings")
    if not all(isinstance(note, str) for note in asset.get("uncertainties", [])):
        raise CatalogError("uncertainties must contain strings")
    for inspection in asset.get("inspections", []):
        check_inspection(inspection)
    if "coverage" in asset:
        check_coverage(asset["coverage"])
    if "facets" in asset and (
        not isinstance(asset["facets"], dict)
        or not all(
            isinstance(k, str) and isinstance(v, str)
            for k, v in asset["facets"].items()
        )
    ):
        raise CatalogError("facets must map names to strings")
    if "organization" in asset:
        organization = asset["organization"]
        if (
            not isinstance(organization, dict)
            or organization.get("action")
            not in (
                "keep",
                "navigate",
                "consolidate",
                "split",
                "relocate",
                "investigate",
            )
            or not isinstance(organization.get("rationale"), str)
            or not organization["rationale"].strip()
        ):
            raise CatalogError("organization requires action and rationale")
        destination = organization.get("proposed_path")
        if destination is not None and (
            not isinstance(destination, str) or not Path(destination).is_absolute()
        ):
            raise CatalogError("organization proposed_path must be absolute or null")
        dependencies = organization.get("dependencies", [])
        if not isinstance(dependencies, list) or not all(
            isinstance(item, str) for item in dependencies
        ):
            raise CatalogError("organization dependencies must be strings")
    if "related_paths" in asset:
        if not isinstance(asset["related_paths"], list) or not all(
            isinstance(r, dict)
            and all(
                isinstance(r.get(k), str) and r[k].strip()
                for k in ("path", "type", "basis")
            )
            and Path(r["path"]).is_absolute()
            for r in asset["related_paths"]
        ):
            raise CatalogError("related_paths require absolute path, type and basis")
    for relation in asset.get("relations", []):
        if not isinstance(relation, dict) or not all(
            isinstance(relation.get(k), str) and relation[k].strip()
            for k in ("type", "target_id", "basis")
        ):
            raise CatalogError("relation requires nonempty type, target_id, and basis")
        try:
            if str(uuid.UUID(relation["target_id"])) != relation["target_id"]:
                raise ValueError
        except ValueError:
            raise CatalogError(
                f"relation target is not a UUID: {relation['target_id']}"
            ) from None
    if require_path:
        path = Path(asset["current_path"])
        location = asset.get("current_location")
        if isinstance(location, dict) and location.get("status") in (
            "missing",
            "offline_mount",
            "denied",
            "inaccessible",
            "wrong_type",
        ):
            if (
                location.get("path") != asset["current_path"]
                or asset.get("location_status") != location["status"]
                or not all(
                    isinstance(location.get(k), str) and location[k].strip()
                    for k in ("actor", "basis", "reason", "observed_at")
                )
            ):
                raise CatalogError(
                    "unavailable location requires consistent path, status and attributed evidence"
                )
            actual = location_diagnosis(path, asset["kind"])
            if actual["status"] != location["status"]:
                raise CatalogError(
                    f"availability observation is stale for {path}; record a fresh observation"
                )
            return
        check_path_kind(path, asset["kind"])
        actual = identity(path)
        if not same_identity(location_identity(asset), actual, asset["kind"]):
            raise CatalogError(f"identity mismatch for {asset['current_path']}")


def validate_catalog(catalog: Any, *, check_paths: bool = True) -> None:
    if (
        not isinstance(catalog, dict)
        or catalog.get("schema_version") != SCHEMA_VERSION
        or not isinstance(catalog.get("updated_at"), str)
        or not isinstance(catalog.get("assets"), list)
    ):
        raise CatalogError(
            "catalog must be an object with schema_version 1, updated_at, and assets list"
        )
    ids: set[str] = set()
    paths: set[str] = set()
    for asset in catalog["assets"]:
        check_asset(asset, require_path=check_paths)
        if asset["id"] in ids:
            raise CatalogError(f"duplicate asset id: {asset['id']}")
        if asset["current_path"] in paths:
            raise CatalogError(f"duplicate current_path: {asset['current_path']}")
        ids.add(asset["id"])
        paths.add(asset["current_path"])
    for asset in catalog["assets"]:
        for relation in asset.get("relations", []):
            if relation["target_id"] not in ids:
                raise CatalogError(f"dangling relation target: {relation['target_id']}")


def load_catalog(path: Path, *, paths: bool = True) -> dict[str, Any]:
    catalog = read_json(path)
    validate_catalog(catalog, check_paths=paths)
    return catalog


def observation_list(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        rows = value
    elif isinstance(value, dict) and isinstance(value.get("observations"), list):
        rows = value["observations"]
    else:
        raise CatalogError("observations JSON must be a list")
    if not all(isinstance(row, dict) for row in rows):
        raise CatalogError("each observation must be an object")
    return rows


def observation_asset(row: dict[str, Any]) -> dict[str, Any]:
    item = copy.deepcopy(row)
    item.setdefault("id", str(uuid.uuid4()))
    item.setdefault("kind", "file")
    item.setdefault("previous_paths", [])
    item.setdefault("tags", [])
    item.setdefault("inspections", [])
    item.setdefault("uncertainties", [])
    item.setdefault("relations", [])
    check_asset(item, require_path=False, require_identity=False)
    p = Path(item["current_path"])
    check_path_kind(p, item["kind"])
    for inspection in item["inspections"]:
        # Keep the authored context alongside the observation.  This prevents
        # a later asset-level edit from rewriting the meaning of old evidence.
        inspection.setdefault("title", item["title"])
        inspection.setdefault("description", item["description"])
    observed = identity(p)
    old = item.get("identity")
    if old is not None and not same_identity(old, observed, item["kind"]):
        raise CatalogError(f"supplied identity mismatch for {p}")
    extras = (
        {k: v for k, v in old.items() if k not in observed}
        if isinstance(old, dict)
        else {}
    )
    item["identity"] = {**observed, **extras}
    return item


def merge_asset(
    old: dict[str, Any], incoming: dict[str, Any], *, on_conflict: str = "replace"
) -> dict[str, Any]:
    # Preserve annotation keys unknown to this version and merge known fields.
    merged = copy.deepcopy(old)
    old_identity = old.get("identity")
    if old_identity is not None and not same_identity(
        old_identity, incoming["identity"], old["kind"]
    ):
        raise CatalogError(
            f"refusing replacement at {incoming['current_path']}; identity differs from catalog"
        )
    identity_fields = (
        {**old_identity, **incoming["identity"]}
        if isinstance(old_identity, dict)
        else incoming["identity"]
    )
    conflicts = copy.deepcopy(old.get("annotation_conflicts", []))
    list_fields = (
        "previous_paths",
        "tags",
        "inspections",
        "uncertainties",
        "relations",
        "related_paths",
    )
    for key, value in incoming.items():
        if key == "facets" and key in old:
            facets = copy.deepcopy(old[key])
            for facet, proposed in value.items():
                if facet in facets and facets[facet] != proposed:
                    if on_conflict == "error":
                        raise CatalogError(
                            f"conflicting facets.{facet} for {incoming['current_path']}"
                        )
                    if on_conflict == "record":
                        conflict = {
                            "field": f"facets.{facet}",
                            "retained": facets[facet],
                            "proposed": proposed,
                            "inspections": incoming["inspections"],
                        }
                        if conflict not in conflicts:
                            conflicts.append(copy.deepcopy(conflict))
                        continue
                facets[facet] = copy.deepcopy(proposed)
            merged[key] = facets
            continue
        if (
            key in old
            and old[key] != value
            and key not in (*list_fields, "identity", "annotation_conflicts")
        ):
            if on_conflict == "error":
                raise CatalogError(f"conflicting {key} for {incoming['current_path']}")
            if on_conflict == "record":
                conflict = {
                    "field": key,
                    "retained": old[key],
                    "proposed": value,
                    "inspections": incoming["inspections"],
                }
                if conflict not in conflicts:
                    conflicts.append(copy.deepcopy(conflict))
                continue
        if key != "annotation_conflicts":
            merged[key] = copy.deepcopy(value)
    if conflicts:
        merged["annotation_conflicts"] = conflicts
    merged["identity"] = identity_fields
    for key in list_fields:
        values = []
        seen = set()
        for value in [*old.get(key, []), *incoming.get(key, [])]:
            marker = json.dumps(
                value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            if marker not in seen:
                values.append(copy.deepcopy(value))
                seen.add(marker)
        if values or key in old or key in incoming:
            merged[key] = values
    return merged


def write_catalog(path: Path, catalog: dict[str, Any]) -> None:
    catalog["updated_at"] = now()
    text = json.dumps(catalog, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_publish(path, text.encode("utf-8"), fsync=True, mode=0o600)


def locked(path: Path):
    lock = path.with_name(path.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    f = lock.open("a+")
    fcntl.flock(f.fileno(), fcntl.LOCK_EX)
    return f


def cmd_import(args: argparse.Namespace) -> int:
    path = Path(args.catalog)
    rows = [
        row
        for source in args.observations
        for row in observation_list(read_json(Path(source)))
    ]
    with locked(path):
        if entry_exists(path):
            # Existing unrelated paths may be temporarily absent while a
            # batch of external renames is being repaired.
            catalog = load_catalog(path, paths=False)
        else:
            catalog = {
                "schema_version": SCHEMA_VERSION,
                "updated_at": now(),
                "assets": [],
            }
        additions = [observation_asset(row) for row in rows]
        assets = catalog["assets"]
        by_id = {x["id"]: i for i, x in enumerate(assets)}
        by_path = {x["current_path"]: i for i, x in enumerate(assets)}
        seen_ids: set[str] = set()
        seen_paths: set[str] = set()
        for row, item in zip(rows, additions, strict=True):
            if item["id"] in seen_ids:
                raise CatalogError(f"duplicate asset id in observations: {item['id']}")
            if item["current_path"] in seen_paths:
                raise CatalogError(
                    f"duplicate current_path in observations: {item['current_path']}"
                )
            seen_ids.add(item["id"])
            seen_paths.add(item["current_path"])
            index = by_id.get(item["id"], by_path.get(item["current_path"]))
            old = assets[index] if index is not None else None
            if (
                old is not None
                and old["current_path"] == item["current_path"]
                and "id" not in row
            ):
                item["id"] = old["id"]
            if (
                old is not None
                and old["id"] == item["id"]
                and old["current_path"] != item["current_path"]
            ):
                raise CatalogError(f"asset path changed; use relocate for {item['id']}")
            if (
                old is not None
                and old["current_path"] == item["current_path"]
                and "id" in row
                and row["id"] != old["id"]
            ):
                raise CatalogError(f"current_path already belongs to asset {old['id']}")
            if old is None:
                index = len(assets)
                assets.append(item)
            else:
                assets[index] = merge_asset(old, item, on_conflict=args.on_conflict)
            by_id[item["id"]] = index
            by_path[item["current_path"]] = index
        validate_catalog(catalog, check_paths=False)
        write_catalog(path, catalog)
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    if args.offset < 0 or (args.limit is not None and args.limit < 0):
        raise CatalogError("search offset and limit must be nonnegative")
    catalog = load_catalog(Path(args.catalog), paths=False)
    needle = args.text.casefold()
    matched = 0
    emitted = 0
    for asset in catalog["assets"]:
        if args.kind and asset["kind"] != args.kind:
            continue
        hay = json.dumps(asset, ensure_ascii=False).casefold()
        if needle in hay:
            matched += 1
            if matched <= args.offset:
                continue
            if args.limit is not None and emitted >= args.limit:
                break
            print(json.dumps(asset, ensure_ascii=sys.stdout.isatty(), sort_keys=True))
            emitted += 1
    return 0


def cmd_coverage(args: argparse.Namespace) -> int:
    catalog = load_catalog(Path(args.catalog), paths=False)
    assets = catalog["assets"]
    selected = [a for a in assets if not args.kind or a["kind"] == args.kind]
    result = {
        "schema": "sinnix.file-catalog-coverage.v1",
        "catalog_updated_at": catalog["updated_at"],
        "asset_count": len(selected),
        "kinds": dict(Counter(a["kind"] for a in selected)),
        "inspection_status": dict(
            Counter(a.get("coverage", {}).get("status", "unrecorded") for a in selected)
        ),
        "organization_actions": dict(
            Counter(
                a.get("organization", {}).get("action", "unrecorded") for a in selected
            )
        ),
        "assets_with_conflicts": sum(
            bool(a.get("annotation_conflicts")) for a in selected
        ),
        "scope": "Catalog records only. Inherited taxonomy is not inspection; overlapping collection counts are not summed. No filesystem census denominator is implied.",
    }
    print(
        json.dumps(result, ensure_ascii=sys.stdout.isatty(), indent=2, sort_keys=True)
    )
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    catalog = load_catalog(Path(args.catalog), paths=False)
    for asset in catalog["assets"]:
        if asset["id"] == args.id:
            print(
                json.dumps(
                    asset, ensure_ascii=sys.stdout.isatty(), indent=2, sort_keys=True
                )
            )
            return 0
    return fail(f"asset id not found: {args.id}")


def cmd_relocate(args: argparse.Namespace) -> int:
    path, new_path = Path(args.catalog), Path(normalized(args.new_path))
    with locked(path):
        # Relocation is the one operation that intentionally starts with the
        # old current_path absent; validate every other catalog invariant first.
        catalog = load_catalog(path, paths=False)
        target = next((a for a in catalog["assets"] if a["id"] == args.id), None)
        if target is None:
            raise CatalogError(f"asset id not found: {args.id}")
        old_path = Path(target["current_path"])
        if entry_exists(old_path):
            raise CatalogError(
                f"old path still exists; perform the external rename first: {old_path}"
            )
        if any(
            a is not target and a["current_path"] == str(new_path)
            for a in catalog["assets"]
        ):
            raise CatalogError(f"new path already belongs to another asset: {new_path}")
        actual = identity(new_path)
        check_path_kind(new_path, target["kind"])
        known = location_identity(target)
        if not same_identity(known, actual, target["kind"]):
            raise CatalogError("new path identity does not match catalog")
        prior = copy.deepcopy(target["identity"])
        continuity = same_identity(prior, actual, target["kind"])
        target.setdefault("relocations", []).append(
            {
                "at": now(),
                "source": str(old_path),
                "destination": str(new_path),
                "recorded_location_identity": copy.deepcopy(known),
                "after": actual,
                "prior_catalog_identity": prior,
                "prior_identity_matches": continuity,
                "basis": "Destination matches last reviewed location metadata; payload hashes are not reverified.",
            }
        )
        target.setdefault("previous_paths", []).append(target["current_path"])
        target["current_path"] = str(new_path)
        extras = {k: v for k, v in prior.items() if k not in actual}
        target["identity"] = {**actual, **(extras if continuity else {})}
        record_relocated_location(target, str(old_path), actual)
        validate_catalog(catalog, check_paths=False)
        write_catalog(path, catalog)
    return 0


def cmd_prepare_relocation(args: argparse.Namespace) -> int:
    """Bind a metadata transaction to a catalog digest and pre-rename identities."""
    path = Path(args.catalog)
    with locked(path):
        raw = path.read_bytes()
        catalog = load_catalog(path, paths=False)
        moves = read_json(Path(args.moves))
        if not isinstance(moves, list) or not moves:
            raise CatalogError(
                "moves must be a nonempty list of source/destination objects"
            )
        for move in moves:
            normalized(move["source"])
            normalized(move["destination"])
            if move["source"] == move["destination"]:
                raise CatalogError("source and destination must differ")
        # Every explicit move root needs address history, even when the file
        # has not been inspected before. Enroll metadata only in the prepared
        # transaction; nothing is published until the physical move verifies.
        existing_paths = {asset["current_path"] for asset in catalog["assets"]}
        new_assets = []
        for move in moves:
            source = Path(move["source"])
            # A root-prefix migration maps existing records; "/" is not
            # itself a physically movable collection.
            if str(source) == "/" or str(source) in existing_paths:
                continue
            if not entry_exists(source):
                if args.retain_unavailable:
                    continue
                raise CatalogError(f"uncatalogued move source is missing: {source}")
            mode = source.lstat().st_mode
            if stat.S_ISREG(mode):
                kind = "file"
            elif stat.S_ISDIR(mode):
                kind = "collection"
            else:
                raise CatalogError(
                    f"uncatalogued move source is not a regular file or directory: {source}"
                )
            asset = {
                "id": str(uuid.uuid4()),
                "kind": kind,
                "current_path": str(source),
                "title": source.name,
                "description": "Location recorded for an explicit filesystem relocation; payload not inspected.",
                "identity": identity(source),
                "previous_paths": [],
                "tags": [],
                "relations": [],
                "inspections": [
                    {
                        "method": "metadata",
                        "scope": "explicit move root; filesystem identity only",
                        "basis": "Prepared relocation observation",
                    }
                ],
                "uncertainties": ["Historical payload continuity is not asserted."],
                "coverage": {
                    "status": "metadata_only",
                    "scope": "move root; descendants and payload not inspected",
                    "unit": "object",
                    "discovered_count": None,
                    "inspected_count": 0,
                },
            }
            check_asset(asset, require_path=False)
            new_assets.append(asset)
            existing_paths.add(str(source))
        rows, unavailable = [], []
        paths = set()
        for asset in [*catalog["assets"], *new_assets]:
            old = asset["current_path"]
            destination = relocate_path(old, moves)
            if destination in paths:
                raise CatalogError(f"relocation would collide at {destination}")
            paths.add(destination)
            if destination == old:
                continue
            source = Path(old)
            if not entry_exists(source) and args.retain_unavailable:
                unavailable.append(
                    {
                        "id": asset["id"],
                        "source": old,
                        "destination": destination,
                        "reason": "Already unavailable before cutover; no physical continuity or new current location asserted.",
                    }
                )
                continue
            check_path_kind(source, asset["kind"])
            observed = identity(source)
            continuity = same_identity(asset["identity"], observed, asset["kind"])
            if (
                not same_identity(location_identity(asset), observed, asset["kind"])
                and not args.record_existing_drift
            ):
                raise CatalogError(
                    f"existing identity drift: {old}; audit and explicitly record it first"
                )
            rows.append(
                {
                    "id": asset["id"],
                    "source": old,
                    "destination": destination,
                    "before": observed,
                    "catalog_identity": asset["identity"],
                    "prior_identity_matches": continuity,
                    "source_reused_as_container": destination.startswith(
                        old.rstrip("/") + "/"
                    ),
                }
            )
        receipt = {
            "schema": "sinnix.catalog-relocation.v1",
            "prepared_at": now(),
            "catalog_sha256": hashlib.sha256(raw).hexdigest(),
            "moves": moves,
            "assets": rows,
            "new_assets": new_assets,
            "unavailable": unavailable,
        }
        output = Path(args.output)
        if entry_exists(output):
            raise CatalogError(f"refusing to overwrite relocation receipt: {output}")
        atomic_publish(
            output,
            (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode(),
            fsync=True,
            mode=0o600,
        )
    return 0


def cmd_relocate_batch(args: argparse.Namespace) -> int:
    """Publish all metadata changes once; a failed check leaves the catalog intact."""
    path = Path(args.catalog)
    receipt = read_json(Path(args.receipt))
    if receipt.get("schema") != "sinnix.catalog-relocation.v1":
        raise CatalogError("unsupported relocation receipt")
    with locked(path):
        if hashlib.sha256(path.read_bytes()).hexdigest() != receipt["catalog_sha256"]:
            raise CatalogError(
                "stale catalog digest; prepare a new receipt before renaming"
            )
        catalog = load_catalog(path, paths=False)
        # New metadata records share the exact same relocation checks and
        # catalog commit as existing ones, including collision and stale checks.
        current_paths = {asset["current_path"] for asset in catalog["assets"]}
        sources = {move["source"] for move in receipt["moves"]}
        for asset in receipt.get("new_assets", []):
            check_asset(asset, require_path=False)
            if (
                asset["current_path"] not in sources
                or asset["current_path"] in current_paths
            ):
                raise CatalogError(
                    "new relocation asset is not an unregistered move root"
                )
            if asset.get("previous_paths") or asset.get("relocations"):
                raise CatalogError("new relocation asset must not assert prior history")
            current_paths.add(asset["current_path"])
            catalog["assets"].append(asset)
        validate_catalog(catalog, check_paths=False)
        by_id = {asset["id"]: asset for asset in catalog["assets"]}
        expected = {
            asset["id"]
            for asset in catalog["assets"]
            if relocate_path(asset["current_path"], receipt["moves"])
            != asset["current_path"]
        }
        rows = receipt["assets"]
        unavailable = receipt.get("unavailable", [])
        combined = [*rows, *unavailable]
        if (
            len(combined) != len({row["id"] for row in combined})
            or {row["id"] for row in combined} != expected
        ):
            raise CatalogError("receipt must include every affected asset exactly once")
        for row in unavailable:
            asset = by_id[row["id"]]
            if asset["current_path"] != row["source"]:
                raise CatalogError("stale unavailable-asset exception")
            if entry_exists(Path(row["source"])) or entry_exists(
                Path(row["destination"])
            ):
                raise CatalogError(
                    "unavailable-asset exception now has a live candidate; inspect its identity"
                )
            record_location(
                asset,
                {
                    "observed_at": now(),
                    **row,
                    "path": row["source"],
                    "status": "unavailable",
                    "actor": "sinnix-file-catalog",
                    "action": "unavailable",
                    "basis": "Prepared relocation exception; source and destination remain unavailable.",
                    "content_continuity": "unverified",
                },
            )
        for row in rows:
            asset = by_id[row["id"]]
            old, destination = normalized(row["source"]), normalized(row["destination"])
            if (
                asset["current_path"] != old
                or asset["identity"] != row["catalog_identity"]
            ):
                raise CatalogError(f"stale receipt for {row['id']}")
            if relocate_path(old, receipt["moves"]) != destination:
                raise CatalogError(
                    f"receipt destination disagrees with moves: {destination}"
                )
            if entry_exists(Path(old)):
                source = Path(old)
                reused = (
                    row.get("source_reused_as_container")
                    and destination.startswith(old.rstrip("/") + "/")
                    and source.is_dir()
                    and not source.is_symlink()
                    and not same_identity(row["before"], identity(source), "collection")
                )
                if not reused:
                    raise CatalogError(f"old address still exists: {old}")
            current = Path(destination)
            # Follows a link: any address that reaches the object is recorded.
            # Skwir's move refuses links, because it changes the entry itself.
            check_path_kind(current, asset["kind"])
            actual = identity(current)
            if not same_identity(row["before"], actual, asset["kind"]):
                raise CatalogError(f"pre/post rename identity mismatch: {destination}")
            asset.setdefault("previous_paths", []).append(old)
            asset.setdefault("relocations", []).append(
                {
                    "at": now(),
                    "source": old,
                    "destination": destination,
                    "before": row["before"],
                    "after": actual,
                    "prior_catalog_identity": row["catalog_identity"],
                    "prior_identity_matches": row["prior_identity_matches"],
                    "basis": "Same object verified immediately before and after external rename; older observation retained without a continuity claim when mismatched.",
                }
            )
            asset["current_path"] = destination
            # Hashes are attributed observations, never silently certified for a
            # changed object. Keep them in prior_catalog_identity in that case.
            extras = {
                key: value
                for key, value in asset["identity"].items()
                if key not in actual
            }
            asset["identity"] = {
                **actual,
                **(extras if row["prior_identity_matches"] else {}),
            }
            record_relocated_location(asset, old, actual)
        validate_catalog(catalog, check_paths=False)
        write_catalog(path, catalog)
    return 0


def cmd_resolve(args: argparse.Namespace) -> int:
    catalog = load_catalog(Path(args.catalog), paths=False)
    path = str(resolve_historical_path(catalog, args.path, asset_id=args.id))
    print(json.dumps(path, ensure_ascii=True) if sys.stdout.isatty() else path)
    return 0


def location_diagnosis(path: Path, kind: str) -> dict:
    external = next(
        (
            root
            for root in (Path("/outer-realm"), Path("/neo-outer-realm"), Path("/mnt"))
            if path.is_relative_to(root)
        ),
        None,
    )
    if external is not None:
        try:
            mounted = read_mountpoints()
        except (OSError, ValueError) as exc:
            return {
                "status": "inaccessible",
                "reason": f"cannot observe external mounts: {exc}",
            }
        if not has_mounted_ancestor(path, external, mounted):
            return {"status": "offline_mount", "reason": str(external)}
    try:
        info = path.stat()
        if not (
            stat.S_ISDIR(info.st_mode)
            if kind == "collection"
            else stat.S_ISREG(info.st_mode)
        ):
            return {"status": "wrong_type", "reason": "configured object type differs"}
        return {"status": "available", "identity": identity(path)}
    except CatalogError as exc:
        cause = exc.__cause__
        if not isinstance(cause, OSError):
            raise
        status = (
            "denied"
            if isinstance(cause, PermissionError)
            else "missing"
            if isinstance(cause, FileNotFoundError)
            else "inaccessible"
        )
        return {"status": status, "reason": str(cause)}
    except PermissionError as exc:
        return {"status": "denied", "reason": str(exc)}
    except FileNotFoundError as exc:
        return {"status": "missing", "reason": str(exc)}
    except OSError as exc:
        return {"status": "inaccessible", "reason": str(exc)}


def recover_copy(asset: dict[str, Any], row: dict[str, Any], assets: dict) -> None:
    """Recover an unavailable inspected file, not a guessed replacement."""
    prior = copy.deepcopy(asset["identity"])
    digest = prior.get("sha256")
    limit = 8 * 1024 * 1024
    if (
        asset["kind"] != "file"
        or not isinstance(digest, str)
        or len(digest) != 64
        or any(c not in "0123456789abcdef" for c in digest)
        or prior.get("fingerprint_kind", "sha256-full") != "sha256-full"
        or not isinstance(prior.get("size"), int)
        or not 0 <= prior["size"] <= limit
    ):
        raise CatalogError(
            "recovery requires a recorded full SHA-256 for a regular file up to 8 MiB"
        )
    old = Path(asset["current_path"])
    if old.is_symlink() or location_diagnosis(old, "file")["status"] != "missing":
        raise CatalogError("recovery requires the original location to be missing")
    destination = Path(normalized(row["new_path"]))
    if any(
        a is not asset and a["current_path"] == str(destination)
        for a in assets.values()
    ):
        raise CatalogError("recovery destination already belongs to another asset")
    diagnosis = location_diagnosis(destination, "file")
    if diagnosis["status"] != "available" or diagnosis["identity"] != row.get(
        "expected_identity"
    ):
        raise CatalogError("recovery source metadata differs from reviewed observation")
    with os.fdopen(
        os.open(destination, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise CatalogError("recovery requires a bounded regular file")
        for key, attr in [
            ("device", "st_dev"),
            ("inode", "st_ino"),
            ("size", "st_size"),
            ("mtime_ns", "st_mtime_ns"),
        ]:
            if getattr(before, attr) != diagnosis["identity"][key]:
                raise CatalogError("recovery source changed before hashing")
        raw = handle.read(limit + 1)
        after = os.fstat(handle.fileno())
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_mode")
    if (
        any(getattr(before, k) != getattr(after, k) for k in fields)
        or identity(destination) != diagnosis["identity"]
    ):
        raise CatalogError("recovery source changed while hashing")
    if len(raw) != prior["size"] or hashlib.sha256(raw).hexdigest() != digest:
        raise CatalogError("recovered bytes differ from recorded full SHA-256")
    if str(old) not in asset.setdefault("previous_paths", []):
        asset["previous_paths"].append(str(old))
    asset["current_path"] = str(destination)
    asset["identity"] = {**diagnosis["identity"], "sha256": digest}
    record_location(
        asset,
        {
            "observed_at": now(),
            "actor": row["actor"],
            "action": "recover_copy",
            "basis": row["basis"],
            "reason": row["reason"],
            "review_reason": row["reason"],
            "source": str(old),
            "path": str(destination),
            **diagnosis,
            "prior_catalog_identity": prior,
            "content_continuity": "verified_full_sha256",
            "sha256": digest,
        },
    )


def cmd_observe(args: argparse.Namespace) -> int:
    """Explicit reviewed metadata observations or revisions, never guessed continuity."""
    path = Path(args.catalog)
    rows = observation_list(read_json(Path(args.observations)))
    with locked(path):
        if hashlib.sha256(path.read_bytes()).hexdigest() != args.expected_sha256:
            raise CatalogError(
                "stale catalog digest; review current observations before mutation"
            )
        catalog = load_catalog(path, paths=False)
        assets = {a["id"]: a for a in catalog["assets"]}
        seen = set()
        for row in rows:
            if row.get("id") in seen:
                raise CatalogError("duplicate asset observation")
            seen.add(row.get("id"))
            asset = assets[row["id"]]
            action = row.get("action")
            if action not in (
                "metadata",
                "content_revision",
                "collection_replacement",
                "unavailable",
                "recover_copy",
            ):
                raise CatalogError("explicit observation action required")
            if not all(
                isinstance(row.get(k), str) and row[k].strip()
                for k in ("actor", "basis", "reason")
            ):
                raise CatalogError("actor, basis and reason required")
            if action == "recover_copy":
                recover_copy(asset, row, assets)
                continue
            diagnosis = location_diagnosis(Path(asset["current_path"]), asset["kind"])
            observation = {
                "observed_at": now(),
                "actor": row["actor"],
                "basis": row["basis"],
                "reason": row["reason"],
                "action": action,
                "path": asset["current_path"],
                **diagnosis,
                "review_reason": row["reason"],
                "content_continuity": "unverified",
            }
            if action == "unavailable":
                if diagnosis["status"] == "available":
                    raise CatalogError("unavailable observation has a live source")
                record_location(asset, observation)
                continue
            if diagnosis["status"] != "available":
                raise CatalogError("cannot observe an unavailable source as available")
            if row.get("expected_identity") != diagnosis["identity"]:
                raise CatalogError("source metadata differs from reviewed observation")
            if action != "metadata":
                if (action == "collection_replacement") != (
                    asset["kind"] == "collection"
                ):
                    raise CatalogError("revision action does not match asset type")
                previous_id = asset.get("revision_id", str(uuid.uuid4()))
                asset.setdefault("revisions", []).append(
                    {
                        "revision_id": previous_id,
                        "identity": copy.deepcopy(asset["identity"]),
                        "inspections": copy.deepcopy(asset["inspections"]),
                        "coverage": copy.deepcopy(asset.get("coverage")),
                        "retired_at": now(),
                        "description": asset["description"],
                        "content_evidence": {
                            key: copy.deepcopy(asset[key])
                            for key in (
                                "enrichment",
                                "visible_text",
                                "outline",
                                "claims",
                            )
                            if key in asset
                        },
                    }
                )
                for key in ("enrichment", "visible_text", "outline", "claims"):
                    asset.pop(key, None)
                asset["description"] = (
                    "Current revision has a location metadata observation. Earlier descriptions and content inspections remain in revision history."
                )
                asset["revision_id"] = str(uuid.uuid4())
                asset["identity"] = diagnosis["identity"]
                asset["inspections"] = [
                    {
                        "method": "metadata",
                        "scope": "current location metadata only",
                        "basis": row["basis"],
                    }
                ]
                asset["coverage"] = {
                    "status": "metadata_only",
                    "scope": "current revision; payload not inspected",
                    "unit": "object",
                    "discovered_count": None,
                    "inspected_count": 0,
                }
            record_location(asset, observation)
        validate_catalog(catalog, check_paths=False)
        write_catalog(path, catalog)
        committed_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    print(json.dumps({"observations": len(rows), "catalog_sha256": committed_sha256}))
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    """Report every location mismatch without reading payloads or changing identity.

    Device-only drift is a diagnosis, never an identity-rebinding waiver.
    Collection membership is deliberately excluded from identity comparison.
    """
    catalog = load_catalog(Path(args.catalog), paths=False)
    rows: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for asset in catalog["assets"]:
        p = Path(asset["current_path"])
        row: dict[str, Any] = {"id": asset["id"], "path": str(p), "kind": asset["kind"]}
        diagnosis = location_diagnosis(p, asset["kind"])
        if diagnosis["status"] != "available":
            row.update(diagnosis)
        else:
            actual = diagnosis["identity"]
            recorded = location_identity(asset)
            # Device remains an observation in the audit even when a complete
            # stable identity permits it to drift during relocation verification.
            differences = identity_differences(
                recorded, actual, asset["kind"], include_device=True
            )
            row["status"] = (
                "match"
                if not differences
                else "device_only_mismatch"
                if list(differences) == ["device"]
                else "identity_mismatch"
            )
            row["content_continuity"] = asset.get("current_location", {}).get(
                "content_continuity", "not_reverified"
            )
            if differences:
                row["differences"] = differences
        counts[row["status"]] = counts.get(row["status"], 0) + 1
        if row["status"] != "match" or args.all:
            rows.append(row)
    result = {
        "schema": "sinnix.file-catalog-audit.v1",
        "observed_at": now(),
        "catalog_updated_at": catalog.get("updated_at"),
        "asset_count": len(catalog["assets"]),
        "counts": counts,
        "scope": "Filesystem metadata only; no payload hash verification or identity rebinding.",
        "findings": rows,
    }
    print(
        json.dumps(result, ensure_ascii=sys.stdout.isatty(), indent=2, sort_keys=True)
    )
    return 0 if counts.get("match", 0) == len(catalog["assets"]) else 1


# ──────────────────────────────────────────────────────────────────────────
# report: render the catalog as a searchable offline page
# ──────────────────────────────────────────────────────────────────────────
def cmd_report(args: argparse.Namespace) -> int:
    """Render authored catalog observations without reading the described payloads."""
    source = Path(args.catalog).resolve()
    catalog = json.loads(read_regular_text(source))
    command_args = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--catalog",
        str(source),
        "report",
        "--template",
        str(args.template.resolve()),
        "--output",
        str(args.output.resolve()),
    ]
    judgments = None
    if args.judgments is not None:
        from sinnix_lib.judgments import read_judgments

        judgments = read_judgments(args.judgments)
        command_args.extend(["--judgments", str(args.judgments.resolve())])
    command = shlex.join(command_args)
    output = render(
        catalog, source, read_regular_text(args.template), command, judgments
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    atomic_publish(args.output, output.encode("utf-8"), fsync=True, mode=0o600)
    print(args.output)
    return 0


# ──────────────────────────────────────────────────────────────────────────
# links: read-only local link audit of explicitly selected index documents;
# native packages and historical reports are not scanned
# ──────────────────────────────────────────────────────────────────────────
# Escape and literal alternatives are disjoint; possessive repetitions prevent
# a missing closing parenthesis from repartitioning the destination exponentially.
INLINE = re.compile(
    r"!?\[(?:\\[^\n]|[^\[\]\\\n])*\]\(\s*(<[^<>\n]+>|(?:\\.|[^\s()\\])++(?:\([^()]*\)(?:\\.|[^\s()\\])*+)*+)[^\n)]*\)"
)
REFERENCE = re.compile(r"^\s{0,3}\[[^\]\n]+\]:\s*(<[^>\n]+>|\S+)", re.M)
# Preserve ordinary backslashes, but decode supported destination escapes
# before URI delimiters are interpreted. Keep the existing escaped-space form.
DESTINATION_ESCAPE = re.compile(r"\\([" + re.escape(string.punctuation + " ") + r"])")


def _unwrap_destination(target: str) -> str:
    return target[1:-1] if target.startswith("<") and target.endswith(">") else target


def link_targets(text: str):
    # Whitespace after the opener may span lines. Once consumed, inline links
    # stay on one line, so incomplete lines cannot repeatedly scan their suffix.
    inline_text = re.sub(r"(\]\()\s+", r"\1", text)
    for line in inline_text.split("\n"):
        if ")" in line:
            for match in INLINE.finditer(line):
                yield _unwrap_destination(match.group(1))
    for match in REFERENCE.finditer(text):
        yield _unwrap_destination(match.group(1))


FAILURES = {
    "invalid-link",
    "missing",
    "denied",
    "inaccessible",
    "invalid-document",
    "wrong-type-document",
    "missing-document",
    "denied-document",
    "inaccessible-document",
}


def access_error(exc: Exception) -> str:
    if isinstance(exc, PermissionError):
        return "denied"
    if isinstance(exc, FileNotFoundError):
        return "missing"
    return "inaccessible"


def audit(manifest: dict) -> dict:
    if manifest.get("schema_version") != 1 or not isinstance(
        manifest.get("documents"), list
    ):
        raise ValueError("expected navigation audit manifest version 1 with documents")
    external = [Path(root) for root in manifest.get("external_roots", [])]
    if any(not root.is_absolute() for root in external):
        raise ValueError("external roots must be absolute")
    mount_error = None
    try:
        mounted = read_mountpoints()
    except (OSError, ValueError) as exc:
        mounted = frozenset()
        mount_error = f"cannot observe external mounts: {exc}"
    rows = []
    for name in manifest["documents"]:
        if not isinstance(name, str) or "\0" in name:
            rows.append({"document": name, "status": "invalid-document"})
            continue
        document = Path(name)
        if not document.is_absolute():
            rows.append({"document": str(document), "status": "invalid-document"})
            continue
        # Mount policy uses a lexical path; stat/read keep filesystem traversal.
        mount_document = Path(os.path.abspath(document))
        if mount_error is not None and any(
            mount_document.is_relative_to(root) for root in external
        ):
            rows.append(
                {
                    "document": str(document),
                    "status": "inaccessible-document",
                    "reason": mount_error,
                }
            )
            continue
        if any(
            mount_document.is_relative_to(root)
            and not has_mounted_ancestor(mount_document, root, mounted)
            for root in external
        ):
            rows.append({"document": str(document), "status": "external-unprobed"})
            continue
        try:
            if not stat.S_ISREG(document.stat().st_mode):
                rows.append(
                    {"document": str(document), "status": "wrong-type-document"}
                )
                continue
            text = prose_mask(read_regular_text(document))
        except NotRegularFile as exc:
            rows.append(
                {
                    "document": str(document),
                    "status": "wrong-type-document",
                    "reason": str(exc),
                }
            )
            continue
        except (OSError, UnicodeError) as exc:
            rows.append(
                {
                    "document": str(document),
                    "status": access_error(exc) + "-document",
                    "reason": str(exc),
                }
            )
            continue
        except ValueError as exc:
            rows.append(
                {
                    "document": str(document),
                    "status": "wrong-type-document",
                    "reason": str(exc),
                }
            )
            continue
        for target in link_targets(text):
            try:
                parsed = urlsplit(DESTINATION_ESCAPE.sub(r"\1", target))
            except ValueError as exc:
                rows.append(
                    {
                        "document": str(document),
                        "target": target,
                        "status": "invalid-link",
                        "reason": str(exc),
                    }
                )
                continue
            if parsed.scheme and parsed.scheme != "file":
                continue
            if parsed.netloc and parsed.netloc != "localhost":
                continue
            if not parsed.path:
                continue
            try:
                decoded = unquote(parsed.path, errors="strict")
            except UnicodeError as exc:
                rows.append(
                    {
                        "document": str(document),
                        "target": target,
                        "status": "invalid-link",
                        "reason": str(exc),
                    }
                )
                continue
            if "\0" in decoded:
                rows.append(
                    {
                        "document": str(document),
                        "target": target,
                        "status": "invalid-link",
                        "reason": "local path contains a null character",
                    }
                )
                continue
            destination = Path(decoded)
            if not destination.is_absolute():
                destination = document.parent / destination
            mount_destination = Path(os.path.abspath(destination))
            offline = any(
                mount_destination.is_relative_to(root)
                and not has_mounted_ancestor(mount_destination, root, mounted)
                for root in external
            )
            row = {
                "document": str(document),
                "target": target,
                "destination": str(destination),
                "status": "external-unprobed",
            }
            if mount_error is not None and any(
                mount_destination.is_relative_to(root) for root in external
            ):
                row.update(status="inaccessible", reason=mount_error)
            elif not offline:
                try:
                    destination.stat()
                    row["status"] = "ok"
                except OSError as exc:
                    row.update(status=access_error(exc), reason=str(exc))
            rows.append(row)
    failed = sum(row["status"] in FAILURES for row in rows)
    return {
        "schema_version": 1,
        "documents": len(manifest["documents"]),
        "links": rows,
        "failures": failed,
    }


def cmd_links(args: argparse.Namespace) -> int:
    result = audit(json.loads(read_regular_text(args.manifest)))
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for row in result["links"]:
            if row["status"] in FAILURES:
                print(f"{row['document']}: {row['status']}: {row.get('target', '')}")
        print(
            f"navigation-audit: {result['documents']} documents, {result['failures']} failures"
        )
    return 1 if result["failures"] else 0


# ──────────────────────────────────────────────────────────────────────────
# publish: stage a report site from a private allowlist, never directories.
# The output must not exist; the caller inspects and atomically publishes the
# staged directory. Nothing in the canonical source trees is changed.
# ──────────────────────────────────────────────────────────────────────────
def publication_path(url: str) -> PurePosixPath:
    """Map one relative URL to the filename served after URL decoding."""
    if (
        not isinstance(url, str)
        or not url
        or any(ord(c) < 32 for c in url)
        or re.search(r"%(?![0-9a-fA-F]{2})", url)
    ):
        raise ValueError(f"unsafe publication URL: {url!r}")
    parsed = urlsplit(url)
    if parsed.scheme or parsed.netloc or parsed.path != url:
        raise ValueError(f"unsafe publication URL: {url!r}")
    decoded = unquote(parsed.path, errors="strict")
    parts = PurePosixPath(decoded)
    if (
        parts.is_absolute()
        or str(parts) != decoded
        or any(part.startswith(".") for part in parts.parts)
        or "\\" in decoded
        or any(ord(c) < 32 for c in decoded)
    ):
        raise ValueError(f"unsafe publication URL: {url!r}")
    return parts


def build(manifest: dict, output: Path) -> None:
    if manifest.get("schema_version") != 1 or not isinstance(
        manifest.get("files"), list
    ):
        raise ValueError("publication manifest requires schema_version 1 and files")
    if output.exists() or output.is_symlink():
        raise ValueError(f"publication output already exists: {output}")
    private = [Path(root).resolve() for root in manifest.get("private_roots", [])]
    entries = []
    urls = set()
    for row in manifest["files"]:
        url, source = row["url"], Path(row["source"])
        parts = publication_path(url)
        serving_path = str(parts)
        if serving_path in urls:
            raise ValueError(f"duplicate publication URL: {url}")
        urls.add(serving_path)
        if not source.is_absolute() or not source.is_file():
            raise ValueError(
                f"publication source must be an existing absolute file: {source}"
            )
        resolved = source.resolve()
        if any(resolved.is_relative_to(root) for root in private):
            raise ValueError(
                f"publication source is inside a private source tree: {source}"
            )
        entries.append((parts, resolved))
    # Refuse file/directory URL collisions before creating anything.
    for url in urls:
        if any(
            str(parent) in urls
            for parent in PurePosixPath(url).parents
            if str(parent) != "."
        ):
            raise ValueError(f"file/directory publication collision: {url}")
    output.mkdir(parents=True, mode=0o755)
    for url, source in entries:
        link = output / str(url)
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(source)


def cmd_publish(args: argparse.Namespace) -> int:
    raw = read_regular_bytes(args.publication, max_bytes=4 << 20)
    build(json.loads(raw), args.output)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sinnix fs catalog")
    parser.add_argument(
        "--catalog", help="catalog JSON path (every command but links and publish)"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("import")
    p.add_argument("observations", nargs="+")
    p.add_argument(
        "--on-conflict",
        choices=("replace", "record", "error"),
        default="replace",
        help="How to handle competing annotations; record retains existing values and attributed proposals",
    )
    p.set_defaults(func=cmd_import)
    p = sub.add_parser("search")
    p.add_argument("text")
    p.add_argument("--kind", choices=("file", "collection"))
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--limit", type=int)
    p.set_defaults(func=cmd_search)
    p = sub.add_parser(
        "coverage",
        help="Summarize explicit inspection coverage, without inherited completion claims",
    )
    p.add_argument("--kind", choices=("file", "collection"))
    p.set_defaults(func=cmd_coverage)
    p = sub.add_parser("show")
    p.add_argument("id")
    p.set_defaults(func=cmd_show)
    p = sub.add_parser("relocate")
    p.add_argument("id")
    p.add_argument("new_path")
    p.set_defaults(func=cmd_relocate)
    p = sub.add_parser(
        "prepare-relocation",
        help="Capture bounded pre-rename identities and a catalog digest",
    )
    p.add_argument("moves")
    p.add_argument("--output", required=True)
    p.add_argument(
        "--record-existing-drift",
        action="store_true",
        help="Retain mismatched older identities as attributed history; certify only this rename",
    )
    p.add_argument(
        "--retain-unavailable",
        action="store_true",
        help="Keep already absent records as explicit unavailable history, without asserting a new identity",
    )
    p.set_defaults(func=cmd_prepare_relocation)
    p = sub.add_parser(
        "relocate-batch",
        help="Atomically publish a prepared metadata relocation after external renames",
    )
    p.add_argument("receipt")
    p.set_defaults(func=cmd_relocate_batch)
    p = sub.add_parser(
        "resolve",
        help="Resolve recorded historical addresses without filesystem aliases",
    )
    p.add_argument("path")
    p.add_argument("--id")
    p.set_defaults(func=cmd_resolve)
    p = sub.add_parser("validate")
    p.set_defaults(func=lambda a: (load_catalog(Path(a.catalog)) or 0) and 0)
    p = sub.add_parser(
        "observe",
        help="Append reviewed location observations or revisions, retaining prior inspections",
    )
    p.add_argument("observations")
    p.add_argument("--expected-sha256", required=True)
    p.set_defaults(func=cmd_observe)
    p = sub.add_parser(
        "audit",
        help="Read-only, all-asset metadata mismatch report; never repairs identity",
    )
    p.add_argument(
        "--all", action="store_true", help="Include matching assets as well as findings"
    )
    p.set_defaults(func=cmd_audit)
    p = sub.add_parser(
        "report", help="Render the catalog as a searchable offline HTML page"
    )
    p.add_argument("--template", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument(
        "--judgments",
        type=Path,
        help="Explicit authored classification ledger; source catalog observations remain unchanged",
    )
    p.set_defaults(func=cmd_report)
    p = sub.add_parser(
        "links", help="Audit local links in the index documents a manifest selects"
    )
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_links, catalog_free=True)
    p = sub.add_parser(
        "publish",
        help="Stage an explicit file-only report site from a publication allowlist",
    )
    p.add_argument("--publication", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.set_defaults(func=cmd_publish, catalog_free=True)
    args = parser.parse_args(argv)
    if args.catalog is None and not getattr(args, "catalog_free", False):
        parser.error(f"{args.command} needs --catalog")
    try:
        return args.func(args)
    except (ValueError, OSError, KeyError, TypeError) as e:
        return fail(str(e))


if __name__ == "__main__":
    raise SystemExit(main())
