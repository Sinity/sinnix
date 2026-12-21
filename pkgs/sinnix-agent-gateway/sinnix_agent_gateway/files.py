from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import shutil
import stat
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from sinnix_lib.atomic import atomic_publish
from sinnix_lib.lock import flock

from .config import GatewayConfig


class FileError(ValueError):
    pass


_SECRET_ROOTS = (
    Path("/run/agenix"),
    Path("/persist/home/sinity/.ssh"),
    Path.home() / ".ssh",
    Path.home() / ".gnupg",
    Path.home() / ".config" / "age",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1_048_576), b""):
            digest.update(chunk)
    return digest.hexdigest()


def move_source_refusal(source: Path, destination: Path) -> str | None:
    """Readiness hint, not an authorization grant or replacement for rename.

    Moving a directory across parents updates its '..' entry and can require
    write access to that directory even when both parents are writable.
    """
    try:
        parent = source.parent.stat()
        current = source.lstat()
        uid = os.geteuid()
        if not os.access(source.parent, os.W_OK | os.X_OK, effective_ids=True):
            return "source parent is not writable/searchable"
        if parent.st_mode & stat.S_ISVTX and uid not in (
            0,
            parent.st_uid,
            current.st_uid,
        ):
            return "source parent sticky-bit ownership forbids removal"
        if (
            stat.S_ISDIR(current.st_mode)
            and source.parent != destination.parent
            and not os.access(source, os.W_OK, effective_ids=True)
        ):
            return "source directory is not writable for a cross-parent rename"
    except OSError as exc:
        return f"source move access cannot be established: {exc}"
    return None


def rename_noreplace(source: Path, destination: Path) -> None:
    """One Linux atomic rename; never emulate it using a hard link and unlink."""
    try:
        function = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise FileError(
            "atomic no-replace rename unavailable; no transfer attempted"
        ) from exc
    function.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    function.restype = ctypes.c_int
    if function(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(source))


def _fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _copy_exclusive(source: Path, destination: Path, *, durable: bool = False) -> None:
    """Stage privately, then publish without replacing another writer's path."""
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".copy-", dir=destination.parent, delete=False
        ) as outgoing:
            temporary = Path(outgoing.name)
            with source.open("rb") as incoming:
                shutil.copyfileobj(incoming, outgoing)
            if durable:
                shutil.copystat(source, outgoing.name, follow_symlinks=False)
                outgoing.flush()
                os.fsync(outgoing.fileno())
        try:
            rename_noreplace(temporary, destination)
        except FileExistsError as exc:
            raise FileError("destination already exists") from exc
        temporary = None
        if durable:
            _fsync_directory(destination.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class PartialMoveError(FileError):
    """The destination is durable but the source could not be removed."""


def _identity(details: os.stat_result) -> tuple[int, ...]:
    # Linux gives ctime a fine-grained value once it has been observed, so any
    # write after a stat() changes it, even within one timer tick.
    return (
        details.st_dev,
        details.st_ino,
        details.st_size,
        details.st_mtime_ns,
        details.st_ctime_ns,
    )


class HostFileService:
    def __init__(self, config: GatewayConfig):
        self.config = config
        # Last stable digest per waited file, so a wait rereads a file only
        # after it changes.
        self._digests: dict[Path, tuple[tuple[int, ...], str]] = {}

    @contextmanager
    def mutation_lock(self, *paths: Path | str) -> Iterator[None]:
        """Serialize cooperating gateway mutations of the same canonical paths.

        Independent writers outside the gateway are not covered; preconditions
        stay advisory with respect to them.
        """
        keys = sorted(
            {
                hashlib.sha256(
                    os.fsencode(Path(path).expanduser().absolute().resolve())
                ).hexdigest()
                for path in paths
            }
        )
        with ExitStack() as stack:
            for key in keys:
                stack.enter_context(
                    flock(self.config.state_dir / "file-locks" / f"{key}.lock")
                )
            yield

    def _resolve(self, path: str, *, existing: bool) -> Path:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = Path.home() / candidate
        try:
            resolved = candidate.resolve(strict=existing)
        except FileNotFoundError as exc:
            raise FileError("path does not exist") from exc
        if not existing:
            try:
                resolved.parent.resolve(strict=True)
            except FileNotFoundError as exc:
                raise FileError("parent directory does not exist") from exc
        return resolved

    def _destination(self, path: str) -> Path:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = Path.home() / candidate
        if candidate.is_symlink():
            raise FileError("mutating symlinks is not supported")
        if candidate.exists():
            raise FileError("destination already exists")
        return self._resolve(path, existing=False)

    def stat(self, path: str) -> dict[str, Any]:
        target = self._resolve(path, existing=True)
        details = target.stat()
        return {
            "path": str(target),
            "kind": (
                "directory"
                if target.is_dir()
                else "file"
                if target.is_file()
                else "other"
            ),
            "bytes": details.st_size,
            "mode": oct(details.st_mode & 0o777),
            "mtime_ns": details.st_mtime_ns,
            "sha256": _sha256(target) if target.is_file() else None,
        }

    def digest(self, path: str, *, reread: bool = False) -> dict[str, Any]:
        """A regular file's SHA-256, rehashed only when its identity changed.

        `fresh` is true when the digest was read from the content now; a
        cached digest describes the same inode, size and change times.
        """
        target = self._resolve(path, existing=True)
        before = target.stat()
        if not stat.S_ISREG(before.st_mode):
            raise FileError("file hash waits need a regular file")
        identity = _identity(before)
        known = self._digests.get(target)
        if not reread and known is not None and known[0] == identity:
            digest, fresh = known[1], False
        else:
            digest, fresh = _sha256(target), True
            if _identity(target.stat()) == identity:
                self._digests[target] = (identity, digest)
            else:
                # Changed while being read: neither cache nor trust this read.
                self._digests.pop(target, None)
                digest = None
        return {
            "path": str(target),
            "bytes": before.st_size,
            "mtime_ns": before.st_mtime_ns,
            "sha256": digest,
            "fresh": fresh,
        }

    def write(
        self,
        operation: str,
        path: str,
        *,
        content: str | None = None,
        destination: str | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        locked = [path] if destination is None else [path, destination]
        with self.mutation_lock(*locked):
            return self._write_locked(
                operation,
                path,
                content=content,
                destination=destination,
                expected_sha256=expected_sha256,
            )

    def _write_locked(
        self,
        operation: str,
        path: str,
        *,
        content: str | None,
        destination: str | None,
        expected_sha256: str | None,
    ) -> dict[str, Any]:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = Path.home() / candidate
        if candidate.is_symlink():
            raise FileError("mutating symlinks is not supported")
        existing = operation in {"append", "remove", "copy", "move"}
        target = self._resolve(path, existing=existing)
        if operation == "mkdir":
            target.mkdir(mode=0o700)
            return {"operation": operation, "path": str(target), "created": True}
        if operation == "remove":
            if not target.is_file():
                raise FileError("remove supports regular files only")
            before_hash = _sha256(target)
            if expected_sha256 is not None and expected_sha256 != before_hash:
                raise FileError("expected_sha256 does not match the current file")
            target.unlink()
            return {
                "operation": operation,
                "path": str(target),
                "removed": True,
                "previous_sha256": before_hash,
            }
        if operation in {"copy", "move"}:
            if not target.is_file():
                raise FileError(f"{operation} supports regular files only")
            if destination is None:
                raise FileError("destination is required")
            before_hash = _sha256(target)
            if expected_sha256 is not None and expected_sha256 != before_hash:
                raise FileError("expected_sha256 does not match the current file")
            destination_path = self._destination(destination)
            if operation == "copy":
                _copy_exclusive(target, destination_path)
            else:
                refusal = move_source_refusal(target, destination_path)
                if refusal is not None:
                    raise FileError(refusal)
                try:
                    rename_noreplace(target, destination_path)
                except FileExistsError as exc:
                    raise FileError("destination already exists") from exc
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise FileError(
                            f"atomic move failed without overwriting destination: {exc}"
                        ) from exc
                    # Cross-filesystem transfer cannot be globally atomic.
                    # Preserve both objects and report it if source removal
                    # fails; do not blindly remove the only complete copy.
                    # The destination's bytes, metadata and directory entry
                    # are synced before the source is removed so that a crash
                    # never leaves only a durable deletion.
                    _copy_exclusive(target, destination_path, durable=True)
                    if (
                        _sha256(destination_path) != before_hash
                        or _sha256(target) != before_hash
                    ):
                        raise FileError(
                            "source changed during cross-filesystem copy; source and destination retained for reconciliation"
                        ) from None
                    try:
                        target.unlink()
                    except OSError as unlink_error:
                        raise PartialMoveError(
                            "cross-filesystem copy is durable but source removal failed; both paths retained for reconciliation"
                        ) from unlink_error
                    _fsync_directory(target.parent)
            return {
                "operation": operation,
                "path": str(target),
                "destination": str(destination_path),
                "sha256": before_hash,
                "removed": operation == "move",
            }
        if operation not in {"create", "replace", "append"}:
            raise FileError(
                "operation must be create, replace, append, mkdir, remove, "
                "copy, or move"
            )
        if content is None:
            raise FileError("content is required")
        encoded = content.encode()
        if len(encoded) > self.config.max_result_bytes:
            raise FileError("content exceeds configured bound")
        before_hash = _sha256(target) if target.exists() else None
        if expected_sha256 is not None and expected_sha256 != before_hash:
            raise FileError("expected_sha256 does not match the current file")
        if operation == "append":
            with target.open("ab") as handle:
                handle.write(encoded)
        elif operation == "create":
            if not atomic_publish(
                target, encoded, fsync=True, mode=0o600, exclusive=True
            ):
                raise FileError("destination already exists")
        else:
            atomic_publish(target, encoded, fsync=True, mode=0o600)
        return {
            "operation": operation,
            "path": str(target),
            "bytes": len(encoded),
            "previous_sha256": before_hash,
            "sha256": _sha256(target),
        }
