from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from sinnix_agent_gateway.config import GatewayConfig
from sinnix_agent_gateway.digests import sha256_of
from sinnix_agent_gateway.files import FileError, HostFileService


def service(tmp_path: Path) -> HostFileService:
    return HostFileService(
        GatewayConfig(state_dir=tmp_path / "state", projects={}),
    )


def test_operator_write_uses_compare_and_swap_and_receipts(tmp_path: Path) -> None:
    target = tmp_path / "fixture.txt"
    target.write_text("before")
    operator = service(tmp_path)
    before = operator.stat(str(target))["sha256"]

    replaced = operator.write(
        "replace", str(target), content="after", expected_sha256=before
    )
    appended = operator.write(
        "append",
        str(target),
        content="!",
        expected_sha256=replaced["sha256"],
    )

    assert target.read_text() == "after!"
    assert appended["previous_sha256"] == replaced["sha256"]
    with pytest.raises(FileError, match="expected_sha256"):
        operator.write(
            "replace", str(target), content="lost update", expected_sha256=before
        )
    removed = operator.write("remove", str(target), expected_sha256=appended["sha256"])
    assert removed["removed"] is True
    assert not target.exists()


def test_operator_create_publishes_exclusively_and_preserves_replace(
    tmp_path: Path,
) -> None:
    target = tmp_path / "new.txt"
    operator = service(tmp_path)

    created = operator.write("create", str(target), content="new")

    assert target.read_bytes() == b"new"
    assert target.stat().st_mode & 0o777 == 0o600
    assert created["operation"] == "create"
    with pytest.raises(FileError, match="destination already exists"):
        operator.write("create", str(target), content="lost update")
    assert target.read_bytes() == b"new"

    replaced = operator.write("replace", str(target), content="replacement")
    assert target.read_bytes() == b"replacement"
    assert replaced["operation"] == "replace"


def test_operator_copies_and_moves_regular_files_without_replacing_destination(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.txt"
    copy = tmp_path / "copy.txt"
    moved = tmp_path / "moved.txt"
    source.write_text("gateway fixture")
    operator = service(tmp_path)
    source_hash = operator.stat(str(source))["sha256"]

    copied = operator.write(
        "copy", str(source), destination=str(copy), expected_sha256=source_hash
    )
    moved_result = operator.write(
        "move", str(copy), destination=str(moved), expected_sha256=source_hash
    )

    assert source.read_text() == "gateway fixture"
    assert not copy.exists()
    assert moved.read_text() == "gateway fixture"
    assert copied["destination"] == str(copy)
    assert moved_result["removed"] is True
    with pytest.raises(FileError, match="destination already exists"):
        operator.write("move", str(source), destination=str(moved))
    assert source.exists()


def test_operator_rejects_symlink_mutation(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("before")
    link = tmp_path / "target-link.txt"
    link.symlink_to(target)

    with pytest.raises(FileError, match="symlinks"):
        service(tmp_path).write("replace", str(link), content="after")

    assert target.read_text() == "before"


def test_same_filesystem_move_has_no_hardlink_unlink_intermediate(
    tmp_path, monkeypatch
):
    from sinnix_agent_gateway import files

    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.write_text("payload")
    inode = source.stat().st_ino

    def forbidden(*args, **kwargs):
        raise AssertionError(
            "a same-filesystem move must not create an extra hard link"
        )

    monkeypatch.setattr(files.os, "link", forbidden)
    service(tmp_path).write("move", str(source), destination=str(destination))
    assert not source.exists() and destination.read_text() == "payload"
    assert destination.stat().st_ino == inode and destination.stat().st_nlink == 1


def test_nonwritable_source_parent_refused_before_destination_creation(
    tmp_path, monkeypatch
):
    from sinnix_agent_gateway import files

    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.write_text("payload")
    original = files.os.access
    monkeypatch.setattr(
        files.os,
        "access",
        lambda p, mode, **kw: (
            False if Path(p) == source.parent else original(p, mode, **kw)
        ),
    )
    with pytest.raises(FileError, match="source parent"):
        service(tmp_path).write("move", str(source), destination=str(destination))
    assert source.read_text() == "payload" and not destination.exists()


def test_atomic_move_failure_does_not_leave_a_destination(tmp_path, monkeypatch):
    import errno

    from sinnix_agent_gateway import files

    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.write_text("payload")

    def refused(*args, **kwargs):
        raise PermissionError(errno.EACCES, "fixture denial")

    monkeypatch.setattr(files, "rename_noreplace", refused)
    with pytest.raises(FileError, match="atomic move failed"):
        service(tmp_path).write("move", str(source), destination=str(destination))
    assert source.read_text() == "payload" and not destination.exists()


def test_cross_filesystem_unlink_failure_reports_both_preserved_objects(
    tmp_path, monkeypatch
):
    import errno

    from sinnix_agent_gateway import files

    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.write_text("payload")

    original_rename = files.rename_noreplace

    def cross_device(incoming, outgoing):
        if incoming == source:
            raise OSError(errno.EXDEV, "fixture crossing")
        return original_rename(incoming, outgoing)

    monkeypatch.setattr(files, "rename_noreplace", cross_device)
    original = Path.unlink

    def block_source(self, *args, **kwargs):
        if self == source:
            raise PermissionError("fixture denied unlink")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", block_source)
    from sinnix_agent_gateway.files import PartialMoveError

    with pytest.raises(PartialMoveError, match="both paths retained"):
        service(tmp_path).write("move", str(source), destination=str(destination))
    assert source.read_text() == destination.read_text() == "payload"


def test_cross_filesystem_move_syncs_destination_before_removing_source(
    tmp_path, monkeypatch
):
    import errno
    import os

    from sinnix_agent_gateway import files

    source_dir = tmp_path / "a"
    destination_dir = tmp_path / "b"
    source_dir.mkdir()
    destination_dir.mkdir()
    source = source_dir / "source"
    destination = destination_dir / "destination"
    source.write_text("payload")
    events: list[str] = []
    original_rename = files.rename_noreplace

    def cross_device(incoming, outgoing):
        if incoming == source:
            raise OSError(errno.EXDEV, "fixture crossing")
        events.append("publish")
        return original_rename(incoming, outgoing)

    original_fsync = os.fsync

    def record_fsync(descriptor):
        target = os.readlink(f"/proc/self/fd/{descriptor}")
        events.append(f"fsync:{Path(target).name}")
        return original_fsync(descriptor)

    original_unlink = Path.unlink

    def record_unlink(self, *args, **kwargs):
        if self == source:
            events.append("unlink-source")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(files, "rename_noreplace", cross_device)
    monkeypatch.setattr(files.os, "fsync", record_fsync)
    monkeypatch.setattr(Path, "unlink", record_unlink)
    service(tmp_path).write("move", str(source), destination=str(destination))
    assert destination.read_text() == "payload" and not source.exists()
    removal = events.index("unlink-source")
    publish = events.index("publish")
    assert any(e.startswith("fsync:.copy-") for e in events[:publish]), events
    assert "fsync:b" in events[publish:removal], events
    assert "fsync:a" in events[removal:], events


def test_concurrent_gateway_replace_with_same_precondition_conflicts(tmp_path):
    import threading
    import time

    target = tmp_path / "fixture.txt"
    target.write_text("before")
    operator = service(tmp_path)
    before = operator.stat(str(target))["sha256"]
    outcome: list[object] = []

    def second_writer():
        try:
            outcome.append(
                operator.write(
                    "replace", str(target), content="second", expected_sha256=before
                )
            )
        except FileError as exc:
            outcome.append(exc)

    with operator.mutation_lock(target):
        thread = threading.Thread(target=second_writer)
        thread.start()
        time.sleep(0.3)
        assert outcome == [], "writer did not wait for the path lock"
        # The first accepted edit publishes while holding the lock.
        target.write_text("first")
    thread.join(5)
    assert isinstance(outcome[0], FileError)
    assert "expected_sha256" in str(outcome[0])
    assert target.read_text() == "first"


@pytest.mark.parametrize("fail_read", [False, True])
def test_copy_preserves_a_destination_created_during_source_open(
    tmp_path, monkeypatch, fail_read
):
    import os

    source = tmp_path / "source.txt"
    destination = tmp_path / "destination.txt"
    competitor = tmp_path / "competing.txt"
    source.write_bytes(b"source evidence")
    competitor.write_bytes(b"concurrent work")
    expected_inode = competitor.stat().st_ino
    original_open = Path.open
    opened = 0

    def race(path, *args, **kwargs):
        nonlocal opened
        if path == source and args and args[0] == "rb":
            opened += 1
            if opened == 2:  # after source hashing, at the copy's read boundary
                os.replace(competitor, destination)
                if fail_read:
                    raise PermissionError("synthetic source failure")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", race)
    expected = OSError if fail_read else FileError
    with pytest.raises(expected):
        service(tmp_path).write("copy", str(source), destination=str(destination))
    assert destination.read_bytes() == b"concurrent work"
    assert destination.stat().st_ino == expected_inode
    assert source.read_bytes() == b"source evidence"
    assert not list(tmp_path.glob(".copy-*"))


@pytest.mark.parametrize("size", [0, 5, 3 * 1024 * 1024 + 7])
def test_file_digest_matches_the_bytes(tmp_path: Path, size: int) -> None:
    content = bytes(range(256)) * (size // 256) + b"\x00\xff" * (size % 256 // 2)
    target = tmp_path / "content"
    target.write_bytes(content)
    assert sha256_of(target) == hashlib.sha256(content).hexdigest()
