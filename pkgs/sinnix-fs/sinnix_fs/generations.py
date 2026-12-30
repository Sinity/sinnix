"""Publish immutable inventory generations and protect readers until they finish."""

import fcntl
import json
import os
import shutil
import stat
from contextlib import contextmanager
from pathlib import Path

from sinnix_lib.files import open_regular
from sinnix_lib.judgments import read_judgments

from sinnix_fs.judgments import judgment_lock

DERIVED_FILES = ("inventory.duckdb",)


def _sync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def read_json_metadata(path: Path):
    with open_regular(path, "r") as handle:
        return json.load(handle)


def resolve_generation(index_dir: Path) -> tuple[Path, dict]:
    pointer = index_dir / "current"
    try:
        mode = pointer.lstat().st_mode
    except FileNotFoundError:
        raise ValueError(
            "no published generation; restore retained scan inputs explicitly"
        ) from None
    if not stat.S_ISLNK(mode):
        raise ValueError("generation pointer is not a symbolic link")
    generation = pointer.resolve(strict=True)
    if generation.parent != (index_dir / "generations").resolve():
        raise ValueError("generation pointer escapes its owning store")
    manifest = read_json_metadata(generation / "manifest.json")
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema") != "sinnix.fs-generation.v1"
        or manifest.get("generation") != generation.name
    ):
        raise ValueError("invalid generation manifest")
    return generation, manifest


@contextmanager
def _directory_lock(index_dir: Path, mode: int):
    descriptor = os.open(index_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, mode)
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def current_generation(index_dir: Path):
    # The writer holds publication.lock throughout the walk. Readers need
    # only exclude the final switch, and can share the previous result.
    with _directory_lock(index_dir, fcntl.LOCK_SH):
        yield resolve_generation(index_dir)


def publish(stage: Path, manifest: dict) -> Path:
    """Commit a validated candidate under the publisher's single-writer lock."""
    generations = stage.parent
    index_dir = generations.parent
    name = manifest["generation"]
    final = generations / name
    (stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    for filename in (*DERIVED_FILES, "manifest.json"):
        _sync(stage / filename)
    _sync(stage)
    with _directory_lock(index_dir, fcntl.LOCK_EX) as directory:
        # Wait for existing readers before excluding imports. A judgment
        # accepted while we waited belongs in the next build.
        with judgment_lock(index_dir, fcntl.LOCK_SH):
            if (
                read_judgments(index_dir / "judgments.jsonl")["sha256"]
                != manifest["ledger_sha256"]
            ):
                raise ValueError("judgment ledger changed during build")
            pointer = index_dir / (".current-" + name)
            pointer.symlink_to(Path("generations") / name)
            try:
                os.replace(stage, final)
                try:
                    _sync(generations)
                    os.replace(pointer, index_dir / "current")
                except OSError:
                    # Keep the failed receipt and candidate at the same path.
                    os.replace(final, stage)
                    raise
            finally:
                pointer.unlink(missing_ok=True)
            os.fsync(directory)
    return final


def retire_predecessors(final: Path) -> None:
    # All prior readers drained before the switch. New readers can only
    # select final. The publisher still holds its single-writer lock.
    for candidate in final.parent.iterdir():
        if candidate != final and not candidate.is_symlink() and candidate.is_dir():
            shutil.rmtree(candidate)
