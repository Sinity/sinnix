#!/usr/bin/env python3

"""Check /realm against its declared shape.

By default, the taxonomy: root nodes match the shared filesystem layout in
both directions. With --refs, the literal paths under /realm in sinnix,
Lynchpin and Polylogue source must exist. Configuration-derived paths stay
owned by their modules; this covers literals in scripts and adapters,
including references left behind by filesystem moves. Comments and
documentation are classified apart from executable lines, and fixtures are
not checked.
"""

import argparse
import ast
import base64
import io
import json
import os
import re
import stat
import subprocess
import sys
import tokenize
from pathlib import Path

from sinnix_lib.layout import (
    COLLECTION_PATHS,
    MACHINE_LANES,
    OPTIONAL,
    RETIRED_PATHS,
    ROOTS,
)


def metadata(path: Path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def is_tool_cache(path: Path) -> bool:
    node = metadata(path)
    tag = path / "CACHEDIR.TAG"
    if node is None or not stat.S_ISDIR(node.st_mode):
        return False
    marker = metadata(tag)
    if marker is None or not stat.S_ISREG(marker.st_mode):
        return False
    with tag.open("rb") as handle:
        return handle.read(43) == b"Signature: 8a477f597d28d172789f06886806bc55"


def check_taxonomy() -> int:
    status = 0
    inspected = 0
    skipped = 0
    realm_present = False
    prefix = os.environ.get("LAKE_LINT_ROOT_PREFIX", "")
    for absolute, subjects in ROOTS.items():
        root = Path(prefix + absolute)
        try:
            node = metadata(root)
            if node is None:
                print(f"sinnix fs layout: SKIP {root} (not present)", file=sys.stderr)
                skipped += 1
                continue
            if not stat.S_ISDIR(node.st_mode):
                print(
                    f"sinnix fs layout: INVALID root (expected directory without alias): {root}"
                )
                status = 1
                continue
            children = sorted(root.iterdir())
        except OSError as error:
            print(f"sinnix fs layout: INACCESSIBLE root: {root}: {error}")
            status = 1
            continue
        inspected += 1
        if absolute == "/realm":
            realm_present = True
        required = {*subjects, "INVENTORY.md"}
        for path in children:
            try:
                if path.name not in required | OPTIONAL[absolute] and not is_tool_cache(
                    path
                ):
                    print(f"sinnix fs layout: UNEXPECTED node: {path}")
                    status = 1
            except OSError as error:
                print(f"sinnix fs layout: INACCESSIBLE node: {path}: {error}")
                status = 1
        for name in sorted(required):
            path = root / name
            try:
                node = metadata(path)
            except OSError as error:
                print(f"sinnix fs layout: INACCESSIBLE required node: {path}: {error}")
                status = 1
                continue
            if node is None:
                print(f"sinnix fs layout: MISSING required node: {path}")
            elif stat.S_ISLNK(node.st_mode):
                print(f"sinnix fs layout: SYMLINK at canonical node: {path}")
            elif name == "INVENTORY.md" and not stat.S_ISREG(node.st_mode):
                print(f"sinnix fs layout: WRONG TYPE (expected regular file): {path}")
            elif name != "INVENTORY.md" and not stat.S_ISDIR(node.st_mode):
                print(f"sinnix fs layout: WRONG TYPE (expected directory): {path}")
            else:
                continue
            status = 1
    realm = Path(prefix + "/realm")
    if realm_present:
        managed = list(COLLECTION_PATHS.values()) + [
            f"device/sinnix-prime/{relative}" for relative in MACHINE_LANES.values()
        ]
        for relative in managed:
            path = realm / relative
            try:
                node = metadata(path)
                if node is not None and stat.S_ISDIR(node.st_mode):
                    continue
                print(f"sinnix fs layout: INVALID managed directory: {path}")
            except OSError as error:
                print(
                    f"sinnix fs layout: INACCESSIBLE managed directory: {path}: {error}"
                )
            status = 1
        for relative in RETIRED_PATHS:
            path = realm / relative
            try:
                if metadata(path) is not None:
                    print(f"sinnix fs layout: RETIRED managed path recreated: {path}")
                    status = 1
            except OSError as error:
                print(
                    f"sinnix fs layout: INACCESSIBLE retired-path check: {path}: {error}"
                )
                status = 1
    if status == 0:
        if skipped:
            print(
                f"sinnix fs layout: {inspected} present roots match taxonomy; {skipped} absent roots skipped"
            )
        else:
            print("sinnix fs layout: all roots match taxonomy")
    return status


# ── --refs: literal /realm references in source ──

REPOS = {
    "sinnix": Path(
        os.environ.get("SINNIX_ROOT", "/mnt/nvme-1tb/development/project/sinnix/repo")
    ),
    "lynchpin": Path(
        os.environ.get("LYNCHPIN_REPO_ROOT", "/realm/project/sinity-lynchpin/repo")
    ),
    "polylogue": Path(
        os.environ.get(
            "POLYLOGUE_ROOT", "/mnt/nvme-1tb/development/project/polylogue/repo"
        )
    ),
}

PATH_RE = re.compile(r"/realm/[A-Za-z0-9_./+-]*[A-Za-z0-9_/+-]")

COSMETIC_EXTS = {".md"}
COSMETIC_PREFIXES = ("#", "//", "--", "*", '"""', "'''")
REFERENCE_ROLES = {"historical", "migration", "pattern", "optional", "output"}
ROLE_MARKER = re.compile(r"#\s*sinnix-path:\s*([a-z-]+)\b")


class ScanError(RuntimeError):
    """A configured source could not be scanned, rather than being empty."""


def classify_line(line: str) -> str:
    stripped = line.strip()
    if stripped.startswith(COSMETIC_PREFIXES):
        return "cosmetic"
    return "live"


def source_roles(path: Path) -> dict[int, str]:
    """Keep non-input literals visible without treating them as required files.

    Explicit roles live beside their consumer. Examples, help heredocs and
    path selectors can be identified without a second path-exception registry.
    Unparsed code retains the conservative live-reference default.
    """
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    roles: dict[int, str] = {}
    help_end = None
    for number, line in enumerate(lines, 1):
        if help_end is not None:
            roles[number] = "cosmetic"
            if line.strip() == help_end:
                help_end = None
        match = re.search(r"<<-?\s*['\"]?(USAGE|HELP)['\"]?", line)
        if match:
            help_end = match[1]
        if re.search(r"\b[A-Z_]*RETIRED[A-Z_]*\s*=", line):
            roles[number] = "historical"
        marker = ROLE_MARKER.search(line)
        if marker:
            if marker[1] not in REFERENCE_ROLES:
                raise ScanError(f"unknown path role {marker[1]!r}: {path}:{number}")
            roles[number] = marker[1]
    first = text.partition("\n")[0]
    if path.suffix != ".py" and not (first.startswith("#!") and "python" in first):
        return roles
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return roles
    for node in ast.walk(tree):
        kind = None
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else None
            if name == "Example":
                kind = "example"
        elif isinstance(node, ast.JoinedStr):
            kind = "pattern"
        if kind:
            for number in range(node.lineno, (node.end_lineno or node.lineno) + 1):
                roles.setdefault(number, kind)
    return roles


def comment_columns(path: Path) -> dict[int, int]:
    """Python comments can follow executable code on the same source line."""
    if path.suffix != ".py":
        return {}
    try:
        return {
            token.start[0]: token.start[1]
            for token in tokenize.generate_tokens(
                io.StringIO(path.read_text()).readline
            )
            if token.type == tokenize.COMMENT
        }
    except (SyntaxError, tokenize.TokenError, UnicodeError):
        return {}


def selector_literal(line: str, start: int) -> bool:
    """A shell value comparison or case pattern is not a filesystem read."""
    stripped = line.lstrip()
    if stripped.startswith("/realm/") and ")" in line:
        return start < line.index(")")
    if re.match(r"\s*(?:if|elif)\b", line) and re.search(r"(?:==|!=| = )", line):
        end = line.find(";")
        return end < 0 or start < end
    return False


def fixture_file(path: Path, root: Path) -> bool:
    parts = path.relative_to(root).parts
    return (
        parts[0] == "tests"
        or parts[:2] == ("flake", "tests")
        or (
            parts[0] == "pkgs"
            and ("tests" in parts[:-1] or path.name.startswith("test_"))
        )
    )


def docstring_lines(path: Path) -> set[int]:
    if path.suffix not in {".py", ""}:
        return set()
    try:
        source = path.read_text(encoding="utf-8")
        first = source.partition("\n")[0]
        if path.suffix != ".py" and not (first.startswith("#!") and "python" in first):
            return set()
        tree = ast.parse(source)
    except (SyntaxError, UnicodeError):
        # Unparsed source stays eligible for live-path checks.
        return set()
    lines = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    return lines


def inspect_path(path: Path):
    """Only a missing path is absent; access and traversal failures propagate."""
    try:
        return path.stat()
    except FileNotFoundError:
        return None


def scan_repo(name: str, root: Path) -> list[dict]:
    info = inspect_path(root)
    if info is None or not stat.S_ISDIR(info.st_mode):
        raise ScanError(
            f"source repository is unavailable or not a directory: {name}: {root}"
        )
    # Source files only, and only source files -- explicitly, not by
    # excluding known-noisy extensions one at a time. First attempt used -uu
    # (include hidden/gitignored) to catch generated files that might carry a
    # stale baked-in path, and it swept in a lynchpin runtime cache directory
    # of its own (.lynchpin/{cache,generated}) full of captured JSON blobs --
    # data whose VALUES happen to contain path-shaped strings, not code that
    # reads a path. That produced 98,871 "live" references against the
    # roughly 131 the manual survey found; the true population is code, so
    # code is what gets searched.
    proc = subprocess.run(
        [
            "rg",
            "--json",
            "--line-number",
            "--glob",
            "scripts/*",
            "--glob",
            "!scripts/*.*",
            "--glob",
            "*.nix",
            "--glob",
            "*.py",
            "--glob",
            "*.sh",
            "--glob",
            "!.git/**",
            "--glob",
            "!node_modules/**",
            "--glob",
            "!result/**",
            "--glob",
            "!result-*/**",
            PATH_RE.pattern,
            ".",
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if proc.returncode not in (0, 1):  # 1 = no matches, not an error
        raise ScanError(f"rg failed on {name} (exit {proc.returncode}): {proc.stderr}")
    rows = []
    documentation: dict[str, set[int]] = {}
    semantics: dict[str, dict[int, str]] = {}
    comments: dict[str, dict[int, int]] = {}
    # JSON keeps filenames and matched source lines separate even when they
    # contain colons, newlines or carriage returns.
    for record in proc.stdout.split("\n"):
        if not record:
            continue
        try:
            event = json.loads(record)
            if event["type"] != "match":
                continue
            data = event["data"]
            fields = []
            for field in (data["path"], data["lines"]):
                text = field.get("text")
                if text is None:
                    text = base64.b64decode(field["bytes"], validate=True).decode(
                        "utf-8"
                    )
                if not isinstance(text, str):
                    raise ValueError("match text must be a string")
                fields.append(text)
            file_part, text = fields
            lineno = data["line_number"]
            if type(lineno) is not int or lineno < 1:
                raise ValueError("match line number must be positive")
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ScanError(f"cannot decode rg match from {name}: {exc}") from exc
        path = root / file_part
        if fixture_file(path, root):
            kind = "fixture"
        else:
            if file_part not in documentation:
                documentation[file_part] = docstring_lines(path)
                comments[file_part] = comment_columns(path)
                try:
                    semantics[file_part] = source_roles(path)
                except UnicodeError:
                    semantics[file_part] = {}
            kind = (
                "cosmetic"
                if path.suffix in COSMETIC_EXTS
                or int(lineno) in documentation[file_part]
                else semantics[file_part].get(int(lineno), classify_line(text))
            )
        for m in PATH_RE.finditer(text):
            reference_kind = kind
            if kind == "live":
                comment = comments.get(file_part, {}).get(int(lineno))
                if comment is not None and m.start() >= comment:
                    reference_kind = "cosmetic"
                elif selector_literal(text, m.start()):
                    reference_kind = "pattern"
            rows.append(
                {
                    "repo": name,
                    "file": str(path),
                    "line": int(lineno),
                    "path": m.group(0).rstrip("/,;)\"'"),
                    "kind": reference_kind,
                }
            )
    return rows


def scan() -> list[dict]:
    rows: list[dict] = []
    for name, root in REPOS.items():
        rows.extend(scan_repo(name, root))
    return rows


def existing_ancestor(path: str) -> Path | None:
    """The longest prefix of `path` that exists, or None if even /realm
    style roots are gone -- returns None only in a scenario worth flagging
    loudly, since those roots should always exist."""
    p = Path(path)
    while len(p.parts) >= 2:  # include the managed root, but not bare "/"
        if inspect_path(p) is not None:
            return p
        p = p.parent
    return None


def check_refs(*, json_output: bool = False) -> int:
    rows = scan()
    live = [r for r in rows if r["kind"] == "live"]
    unique_paths = sorted({r["path"] for r in live})
    missing: list[tuple[str, Path | None]] = []
    for path in unique_paths:
        if inspect_path(Path(path)) is None:
            missing.append((path, existing_ancestor(path)))

    if json_output:
        print(
            json.dumps(
                {
                    "schema": "sinnix.fs-path-references.v1",
                    "references": rows,
                    "required_paths": len(unique_paths),
                    "missing_required_paths": [path for path, _ in missing],
                    "scope": "Source-literal roles; historical, optional, output and example addresses do not assert current availability.",
                }
            )
        )
        return 1 if missing else 0
    if not missing:
        print(
            f"sinnix fs layout: OK -- {len(unique_paths)} distinct live "
            f"paths across {len(live)} references, all exist"
        )
        return 0

    print(
        f"sinnix fs layout: {len(missing)} of {len(unique_paths)} live "
        f"paths do not exist:",
        file=sys.stderr,
    )
    for path, ancestor in missing:
        sites = [r for r in live if r["path"] == path]
        where = ", ".join(f"{r['repo']}:{r['file']}:{r['line']}" for r in sites[:3])
        more = f" (+{len(sites) - 3} more)" if len(sites) > 3 else ""
        print(f"  {path}", file=sys.stderr)
        print(
            f"    nearest existing ancestor: {ancestor or '(none -- /realm itself?)'}",
            file=sys.stderr,
        )
        print(f"    referenced at: {where}{more}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sinnix fs layout", description=__doc__.splitlines()[0]
    )
    parser.add_argument(
        "--refs",
        action="store_true",
        help="check literal /realm paths in source instead of the taxonomy",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Report all source-reference roles as JSON (with --refs)",
    )
    args = parser.parse_args(argv)
    if args.json and not args.refs:
        parser.error("--json requires --refs")
    if not args.refs:
        return check_taxonomy()
    try:
        return check_refs(json_output=args.json)
    except (ScanError, OSError) as exc:
        print(f"sinnix fs layout: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
