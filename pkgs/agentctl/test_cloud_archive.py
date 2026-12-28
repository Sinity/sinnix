"""What another tool finds in the private directories of `cloud_archive`."""

from __future__ import annotations

import errno
import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agentctl import cloud_archive
from agentctl.cloud_archive import Content, Damaged, Log, deliver, finished

THREAD = "019b8d99-6900-7000-8000-000000000001"
AT = datetime(2026, 1, 5, 10, 0, 0, tzinfo=UTC)


def log(data: bytes = b'{"a":1}\n', *, at: datetime = AT, **about) -> Log:
    content = Content.of_bytes(data)
    return Log("codex", THREAD, at, ".jsonl", content, about)


def files(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_a_log_is_private_and_described(tmp_path: Path) -> None:
    root = tmp_path / "new" / "snapshots"
    one = log(
        client={"name": "codex-cli", "version": "0.180.0"},
        method="codex exec --cloud --json",
        completeness={"start": "complete", "middle": "unknown", "end": "missing"},
        evidence="Synthetic.",
        running=False,
        turn_id="cloud-1",
        disconnected=None,
        internal="no field of the description",
    )
    assert deliver(root, [one]) == [f"20260105T100000Z-{one.digest[:12]}.jsonl"]
    folder = root / "codex" / THREAD
    assert (folder / one.name).read_bytes() == b'{"a":1}\n'
    assert json.loads((folder / f"{one.name}.json").read_text()) == {
        "schema": "hosted-snapshot/1",
        "provider": "codex",
        "session_id": THREAD,
        "retrieved_at": "2026-01-05T10:00:00Z",
        "digest": f"sha256:{one.digest}",
        "client": {"name": "codex-cli", "version": "0.180.0"},
        "method": "codex exec --cloud --json",
        "completeness": {"start": "complete", "middle": "unknown", "end": "missing"},
        "evidence": "Synthetic.",
        "running": False,
        "turn_id": "cloud-1",
    }
    modes = {
        path.name: stat.S_IMODE(path.stat().st_mode)
        for path in (root, folder.parent, folder, *folder.iterdir())
    }
    assert set(modes.values()) == {0o700, 0o600}
    assert modes[one.name] == modes[one.name + ".json"] == 0o600


def test_a_root_that_others_could_read_is_closed(tmp_path: Path) -> None:
    root = tmp_path / "snapshots"
    root.mkdir(mode=0o755)
    deliver(root, [log()])
    assert stat.S_IMODE(root.stat().st_mode) == 0o700


def test_every_new_content_stays_and_the_same_is_written_once(tmp_path: Path) -> None:
    longer, shorter = log(b"1\n2\n"), log(b"2\n", at=AT + timedelta(hours=1))
    assert deliver(tmp_path, [longer, shorter]) == [longer.name, shorter.name]
    before = files(tmp_path)
    again = log(b"1\n2\n", at=AT + timedelta(days=1), evidence="Later.")
    assert deliver(tmp_path, [longer, shorter, again]) == []
    assert files(tmp_path) == before
    assert list(finished(tmp_path, "codex", THREAD)) == [longer.name, shorter.name]


def test_a_dependent_log_is_there_once_for_each_base(tmp_path: Path) -> None:
    """The same tool records can belong to a longer history as well."""
    first, second = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    names = deliver(tmp_path, [log(base_digest=first), log(base_digest=second)])
    assert [name[:16] for name in names] == ["20260105T100000Z", "20260105T100001Z"]
    assert [
        about["base_digest"] for about in finished(tmp_path, "codex", THREAD).values()
    ] == [first, second]
    before = files(tmp_path)
    assert deliver(tmp_path, [log(base_digest=second), log(base_digest=first)]) == []
    assert files(tmp_path) == before


@pytest.mark.parametrize("writes", [1, 2])
def test_a_full_disk_leaves_nothing_that_looks_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writes: int
) -> None:
    """The first write is the log, the second its description."""
    publish, calls = cloud_archive.atomic_publish_at, []

    def full(*arguments, **options):
        calls.append(arguments[1])
        if len(calls) == writes:
            raise OSError(errno.ENOSPC, "No space left on device")
        return publish(*arguments, **options)

    one = log()
    with monkeypatch.context() as patch:
        patch.setattr(cloud_archive, "atomic_publish_at", full)
        with pytest.raises(OSError, match="No space left"):
            deliver(tmp_path, [one])
    assert calls == [one.name, one.name + ".json"][:writes]
    assert finished(tmp_path, "codex", THREAD) == {}
    # The next run completes the same log.
    assert deliver(tmp_path, [one]) == [one.name]
    assert len(files(tmp_path)) == 2


def test_a_source_that_changes_while_it_is_copied_is_not_delivered(
    tmp_path: Path,
) -> None:
    source, root = tmp_path / "source", tmp_path / "root"
    source.write_bytes(b"one\ntwo\n")
    content = Content.of_file(source, 4)  # a file that still grows
    assert (content.size, content.bytes()) == (4, b"one\n")
    source.write_bytes(b"One\ntwo\n")
    with pytest.raises(Damaged):
        deliver(root, [Log("codex", THREAD, AT, ".jsonl", content, {})])
    assert files(root) == {}
    with pytest.raises(Damaged):
        Content.of_file(source, 100)


def test_damage_in_the_archive_is_an_error(tmp_path: Path) -> None:
    one = log()
    (tmp_path / "codex" / THREAD).mkdir(parents=True)
    path = tmp_path / "codex" / THREAD / one.name
    path.write_bytes(b"something else")
    with pytest.raises(Damaged):
        deliver(tmp_path, [one])
    path.with_name(one.name + ".json").write_text("{}")
    with pytest.raises(Damaged):
        deliver(tmp_path, [one])


def test_a_newer_line_replaces_the_older_one(tmp_path: Path) -> None:
    def line(revision: int) -> str:
        return json.dumps(
            {
                "provider": "codex",
                "session_id": THREAD,
                "store": "store-1",
                "revision": revision,
            }
        )

    assert cloud_archive.deliver_lines(tmp_path, [line(1)]) == 1
    assert cloud_archive.deliver_lines(tmp_path, [line(1)]) == 0
    assert cloud_archive.deliver_lines(tmp_path, [line(2)]) == 1
    assert files(tmp_path) == {
        f"codex/{THREAD}/store-1.jsonl": line(2).encode() + b"\n"
    }
