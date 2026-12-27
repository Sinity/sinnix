#!/usr/bin/env python3
# @sinnix-package: skip
"""Show what a candidate edit changes in the evaluated host configurations.

Usage: compare-candidate.py [--base REF] [--option PATH]... (PATCH... | --worktree)

Exports the base commit twice, applies the patches (or the checkout's
uncommitted tracked changes) to one copy, evaluates both hosts in each and
compares the system derivation, the evaluation warnings, the files generated
under /etc and in the home directory, and every leaf of each --option path.
Equal option values alone do not establish that an assignment is redundant:
its removal can still change a merge, a warning or a file.

Exits 1 when any system derivation or warning differs. Nothing is built.
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOSTS = ("sinnix-prime", "sinnix-ethereal")
# One evaluation peaks at a few GiB.
PARALLEL = 2
READ = """
c: let
  home = c.home-manager.users.${c.sinnix.user.name} or { };
  sources = files: builtins.mapAttrs (_: f: "${f.source}")
    (builtins.removeAttrs files (builtins.filter (n: !(files.${n}.enable or true)) (builtins.attrNames files)));
  at = path: builtins.foldl' (v: k: v.${if k == "@user@" then c.sinnix.user.name else k}) c path;
in {
  system = c.system.build.toplevel.drvPath;
  warnings = c.warnings;
  etc = sources c.environment.etc;
  home = sources (home.home.file or { });
  options = map at (builtins.fromJSON ''OPTIONS'');
}
"""


def run(*command: str, cwd: Path | None = None, data: bytes | None = None) -> bytes:
    done = subprocess.run(command, cwd=cwd, input=data, capture_output=True)
    if done.returncode:
        sys.exit(f"{' '.join(command[:4])} failed:\n{done.stderr.decode()[-4000:]}")
    return done.stdout


def leaves(value, prefix=""):
    if isinstance(value, dict) and value:
        return {
            path: leaf
            for key, child in value.items()
            for path, leaf in leaves(child, f"{prefix}.{key}").items()
        }
    return {prefix: value}


def evaluate(tree: Path, host: str, options: list[str]) -> dict:
    paths = [
        ["home-manager", "users", "@user@", *option.removeprefix("home.").split(".")]
        if option.startswith("home.")
        else option.split(".")
        for option in options
    ]
    done = subprocess.run(
        ["nix", "eval", "--no-write-lock-file", "--no-eval-cache", "--json"]
        + [f"path:{tree}#nixosConfigurations.{host}.config"]
        + ["--apply", READ.replace("OPTIONS", json.dumps(paths))],
        capture_output=True,
        text=True,
    )
    if done.returncode:
        sys.exit(f"{host}: evaluation failed:\n{done.stderr[-4000:]}")
    document = json.loads(done.stdout)
    document["warnings"] = sorted(
        {
            *document["warnings"],
            *re.findall(r"^evaluation warning: (.*)$", done.stderr, re.M),
        }
    )
    document["options"] = leaves(dict(zip(options, document["options"], strict=True)))
    return document


def report(host: str, before: dict, after: dict) -> bool:
    same = before["system"] == after["system"]
    print(f"{host}: system derivation {'matches' if same else 'differs'}")
    if not same:
        print(f"  nix-diff {before['system']} \\\n    {after['system']}")
    for name in ("etc", "home", "options"):
        old, new = before[name], after[name]
        for key in sorted(old.keys() | new.keys()):
            if key not in new:
                print(f"  {name} - {key} = {json.dumps(old[key])}")
            elif key not in old:
                print(f"  {name} + {key} = {json.dumps(new[key])}")
            elif old[key] != new[key]:
                detail = f": {json.dumps(old[key])} -> {json.dumps(new[key])}"
                print(f"  {name} ~ {key}{detail if name == 'options' else ''}")
    for sign, one, other in (("-", before, after), ("+", after, before)):
        for warning in one["warnings"]:
            if warning not in other["warnings"]:
                print(f"  warning {sign} {warning}")
    return same and before["warnings"] == after["warnings"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("patches", nargs="*", type=Path, metavar="PATCH")
    parser.add_argument(
        "--worktree", action="store_true", help="compare uncommitted tracked changes"
    )
    parser.add_argument(
        "--base", default="HEAD", help="commit to start from (default HEAD)"
    )
    parser.add_argument(
        "--option",
        action="append",
        default=[],
        metavar="PATH",
        help="also compare every leaf below this option, e.g. home.programs.kitty.settings",
    )
    args = parser.parse_args()
    if bool(args.patches) == args.worktree:
        parser.error("give patches or --worktree")
    root = Path(run("git", "rev-parse", "--show-toplevel").decode().strip())
    patches = (
        [run("git", "diff", "--binary", args.base, cwd=root)]
        if args.worktree
        else [patch.read_bytes() for patch in args.patches]
    )
    with tempfile.TemporaryDirectory(prefix="compare-candidate-") as scratch:
        trees = {name: Path(scratch) / name for name in ("base", "candidate")}
        archive = run("git", "archive", "--format=tar", args.base, cwd=root)
        for tree in trees.values():
            tree.mkdir()
            run("tar", "-xf", "-", "-C", str(tree), data=archive)
        for patch in patches:
            run("git", "apply", "-", cwd=trees["candidate"], data=patch)
        with ThreadPoolExecutor(PARALLEL) as pool:
            work = {
                (host, name): pool.submit(evaluate, tree, host, args.option)
                for host in HOSTS
                for name, tree in trees.items()
            }
        equal = [
            report(host, work[host, "base"].result(), work[host, "candidate"].result())
            for host in HOSTS
        ]
    sys.exit(0 if all(equal) else 1)


if __name__ == "__main__":
    main()
