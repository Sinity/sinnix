import json
import os
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sinnix_capture.envelope import SCHEMA, SCHEMA_VERSION, build_envelope
from sinnix_capture.writer import HW_WIDTH, RECOVERY_CHUNK, CaptureWriter, _max_ts
from sinnix_lib import ledger
from sinnix_lib.atomic import atomic_publish
from sinnix_lib.capture_checkpoint import committed_envelope_time


def test_new_capture_data_is_private_even_with_permissive_umask(tmp_path):
    previous = os.umask(0)
    try:
        writer = CaptureWriter(
            tmp_path / "new-root/nested", "private-fixture", host="fixture-host"
        )
        writer.write({"note": "synthetic private content"}, ts=1_700_000_000)
    finally:
        os.umask(previous)
    assert writer.lane_dir.stat().st_mode & 0o777 == 0o700
    assert writer.lane_dir.parent.stat().st_mode & 0o777 == 0o700
    assert writer.lane_dir.parent.parent.stat().st_mode & 0o777 == 0o700
    data_files = [p for p in writer.lane_dir.iterdir() if not p.name.endswith(".lock")]
    assert data_files
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in data_files)


def test_write_produces_envelope_and_daily_file(tmp_path: Path) -> None:
    writer = CaptureWriter(tmp_path, "test-lane", host="fixture-host")
    ts = 1_700_000_000.0
    envelope = writer.write({"k": "v"}, ts=ts)

    assert envelope["schema"] == SCHEMA
    assert envelope["schema_version"] == SCHEMA_VERSION
    assert envelope["lane"] == "test-lane"
    assert envelope["host"] == "fixture-host"
    assert envelope["seq"] == 1
    assert envelope["payload"] == {"k": "v"}
    assert envelope["raw_ref"] is None

    day = time.strftime("%Y%m%d", time.gmtime(ts))
    record_path = tmp_path / "test-lane" / f"test-lane-{day}.jsonl"
    assert record_path.exists()
    lines = record_path.read_text().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == envelope


def test_retried_capture_reuses_the_observation_in_the_original_day(
    tmp_path: Path,
) -> None:
    when = 1_700_000_000.125
    click = {"capture_id": "click-one", "target_url": "https://example.test/"}

    def write_click(_):
        return CaptureWriter(tmp_path, "test-lane", host="fixture").write_once(
            click, when
        )

    with ThreadPoolExecutor(max_workers=3) as workers:
        first, second, third = workers.map(write_click, range(3))
    assert first == second == third
    assert first["seq"] == 1
    assert first["ts"] == when
    writer = CaptureWriter(tmp_path, "test-lane", host="fixture")
    assert list(ledger.iter_jsonl(writer._record_path(when))) == [first]
    assert len(list(ledger.iter_jsonl(writer._index_path))) == 1
    with pytest.raises(ValueError, match="already has another observation"):
        writer.write_once({**click, "target_url": "https://other.test/"}, when)
    distinct = writer.write_once({**click, "capture_id": "click-two"}, when)
    assert distinct["seq"] == 2


def test_seq_is_monotonic_and_persisted_across_instances(tmp_path: Path) -> None:
    first = CaptureWriter(tmp_path, "lane-a")
    e1 = first.write({"n": 1})
    e2 = first.write({"n": 2})
    assert (e1["seq"], e2["seq"]) == (1, 2)
    assert (tmp_path / "lane-a" / "lane-a.seq").stat().st_mode & 0o777 == 0o600

    second = CaptureWriter(tmp_path, "lane-a")
    e3 = second.write({"n": 3})
    assert e3["seq"] == 3


def test_rotation_splits_by_day(tmp_path: Path) -> None:
    writer = CaptureWriter(tmp_path, "lane-b")
    writer.write({"n": 1}, ts=1_700_000_000.0)
    writer.write({"n": 2}, ts=1_700_000_000.0 + 86400)

    lane_dir = tmp_path / "lane-b"
    day_files = sorted(p.name for p in lane_dir.glob("lane-b-2*.jsonl"))
    assert len(day_files) == 2


def test_index_sidecar_has_one_entry_per_write(tmp_path: Path) -> None:
    writer = CaptureWriter(tmp_path, "lane-c")
    for i in range(5):
        writer.write({"n": i}, ts=1_700_000_000.0 + i)

    index_path = tmp_path / "lane-c" / "lane-c-index.jsonl"
    entries = [json.loads(line) for line in index_path.read_text().splitlines()]
    assert [e["seq"] for e in entries] == [1, 2, 3, 4, 5]
    assert all("file" in e and "ts" in e for e in entries)


def test_raw_ref_is_preserved(tmp_path: Path) -> None:
    writer = CaptureWriter(tmp_path, "lane-d")
    envelope = writer.write({"n": 1}, raw_ref="/realm/activity/lane-d/raw/1.bin")
    assert envelope["raw_ref"] == "/realm/activity/lane-d/raw/1.bin"


def test_empty_seq_file_recovers_from_index_without_reusing_numbers(
    tmp_path: Path,
) -> None:
    # Reproduces the 2026-08-16 lane bricking: a process killed between
    # truncating and writing the counter leaves it zero-byte, and every
    # later write died on int(''), which Restart=on-failure escalated into
    # a start-limit-hit that never started again.
    writer = CaptureWriter(tmp_path, "lane-r")
    for i in range(3):
        writer.write({"n": i})
    (tmp_path / "lane-r" / "lane-r.seq").write_text("")

    recovered = CaptureWriter(tmp_path, "lane-r").write({"n": "after"})

    # 4, not 1: restarting the sequence would hand out numbers already on
    # disk, which downstream cannot tell apart from a replayed record.
    assert recovered["seq"] == 4
    index_path = tmp_path / "lane-r" / "lane-r-index.jsonl"
    seqs = [json.loads(line)["seq"] for line in index_path.read_text().splitlines()]
    assert seqs == [1, 2, 3, 4]
    assert len(seqs) == len(set(seqs))


def test_unparsable_seq_file_recovers_from_index(tmp_path: Path) -> None:
    writer = CaptureWriter(tmp_path, "lane-s")
    writer.write({"n": 1})
    writer.write({"n": 2})
    (tmp_path / "lane-s" / "lane-s.seq").write_text("not a number")

    assert CaptureWriter(tmp_path, "lane-s").write({"n": 3})["seq"] == 3


def _checkpoints(path: Path) -> list[tuple[int, float]]:
    data = path.with_name(path.name + ".hw").read_bytes()
    assert len(data) % HW_WIDTH == 0
    rows = [data[i : i + HW_WIDTH].split() for i in range(0, len(data), HW_WIDTH)]
    return [(int(offset), float(high)) for offset, high in rows]


def test_high_water_sidecar_stays_monotonic_over_unordered_ts(tmp_path: Path) -> None:
    """Fails if a late record's ts can sit behind a checkpoint below it."""
    writer = CaptureWriter(tmp_path, "lane", host="h")
    base = 1_700_000_000.0
    for offset in (10.0, 50.0, 20.0, 60.0, 5.0):
        writer.write({"n": offset}, ts=base + offset)
    day = time.strftime("%Y%m%d", time.gmtime(base))
    path = tmp_path / "lane" / f"lane-{day}.jsonl"
    checkpoints = _checkpoints(path)
    assert [high - base for _, high in checkpoints] == [10.0, 50.0, 50.0, 60.0, 60.0]
    ends = [offset for offset, _ in checkpoints]
    assert ends[-1] == path.stat().st_size
    lines = path.read_bytes().splitlines(keepends=True)
    assert ends == [sum(map(len, lines[: i + 1])) for i in range(len(lines))]


def test_high_water_folds_a_record_that_missed_its_checkpoint(tmp_path: Path) -> None:
    """Fails if a crash between the two appends hides a record's ts."""
    writer = CaptureWriter(tmp_path, "lane", host="h")
    base = 1_700_000_000.0
    writer.write({}, ts=base + 1)
    day = time.strftime("%Y%m%d", time.gmtime(base))
    path = tmp_path / "lane" / f"lane-{day}.jsonl"
    with path.open("a") as handle:
        handle.write(json.dumps({"ts": base + 500, "seq": 99}) + "\n")
    writer.write({}, ts=base + 2)
    assert _checkpoints(path)[-1][1] == base + 500


@pytest.mark.parametrize("retry_same_observation", [False, True])
def test_first_checkpoint_recovers_after_envelope_sync(
    tmp_path: Path, monkeypatch, retry_same_observation: bool
) -> None:
    import sinnix_capture.writer as writer_module
    from sinnix_lib.capture_checkpoint import committed_envelope_time

    writer = CaptureWriter(tmp_path, "lane", host="h")
    base = 1_700_000_000.0
    first = {"capture_id": "first"}
    path = writer._record_path(base)

    def interrupted_checkpoint(sidecar, *_args):
        assert path.read_bytes().endswith(b"\n")
        assert sidecar.read_bytes() == b""
        sidecar.write_bytes(b"000")
        raise OSError("interrupted first checkpoint")

    with monkeypatch.context() as fault:
        fault.setattr(writer_module, "_append_high_water", interrupted_checkpoint)
        with pytest.raises(OSError, match="interrupted first checkpoint"):
            writer.write_once(first, base + 900)
    assert committed_envelope_time(path.parent, "lane") == (
        None,
        "checkpoint-incomplete",
    )

    reopened = CaptureWriter(tmp_path, "lane", host="h")
    if retry_same_observation:
        assert reopened.write_once(first, base + 900)["seq"] == 1
    else:
        assert reopened.write({}, ts=base + 1)["seq"] == 2
    assert len(path.read_bytes().splitlines()) == (1 if retry_same_observation else 2)
    assert _checkpoints(path) == [(path.stat().st_size, base + 900)]
    assert committed_envelope_time(path.parent, "lane") == (base + 900, "committed")


def test_daily_file_that_predates_its_sidecar_stays_unindexed(tmp_path: Path) -> None:
    """Fails if an index starting mid-file claims a prefix it never saw."""
    base = 1_700_000_000.0
    day = time.strftime("%Y%m%d", time.gmtime(base))
    lane_dir = tmp_path / "lane"
    lane_dir.mkdir()
    path = lane_dir / f"lane-{day}.jsonl"
    path.write_text(json.dumps({"ts": base + 900, "seq": 1}) + "\n")
    CaptureWriter(tmp_path, "lane", host="h").write({}, ts=base + 1)
    assert not path.with_name(path.name + ".hw").exists()
    assert len(path.read_text().splitlines()) == 2


def test_payload_failure_keeps_allocated_sequence_and_index_behind(
    tmp_path: Path, monkeypatch
) -> None:
    writer = CaptureWriter(tmp_path, "lane-f")
    original = ledger.append_jsonl_records

    def fail_payload(path, records, **kwargs):
        if Path(path).name.startswith("lane-f-2"):
            raise OSError("synthetic payload failure")
        return original(path, records, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "append_jsonl_records", fail_payload)
        with pytest.raises(OSError, match="payload failure"):
            writer.write({"n": 1}, ts=1_700_000_000.0)
    assert (tmp_path / "lane-f" / "lane-f.seq").read_text() == "1\n"
    assert not writer._index_path.exists()
    assert committed_envelope_time(writer.lane_dir, "lane-f") == (None, "no-envelope")
    assert (
        CaptureWriter(tmp_path, "lane-f").write({"n": 2}, ts=1_700_000_001.0)["seq"]
        == 2
    )


def test_index_failure_recovers_retained_payload_before_retry(
    tmp_path: Path, monkeypatch
) -> None:
    writer = CaptureWriter(tmp_path, "lane-i")
    original = ledger.append_jsonl_records

    def fail_index(path, records, **kwargs):
        if Path(path) == writer._index_path:
            raise OSError("synthetic index failure")
        return original(path, records, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "append_jsonl_records", fail_index)
        with pytest.raises(OSError, match="index failure"):
            writer.write({"n": 1}, ts=1_700_000_000.0)
    assert not writer._index_path.exists()
    assert committed_envelope_time(writer.lane_dir, "lane-i") == (
        1_700_000_000.0,
        "committed",
    )
    second = CaptureWriter(tmp_path, "lane-i").write({"n": 2}, ts=1_700_000_001.0)
    assert second["seq"] == 2
    assert [entry["seq"] for entry in ledger.iter_jsonl(writer._index_path)] == [1, 2]
    payloads = list(ledger.iter_jsonl(writer._record_path(1_700_000_000.0)))
    assert [record["payload"]["n"] for record in payloads] == [1, 2]


def test_recovery_refuses_malformed_complete_payload(tmp_path: Path) -> None:
    writer = CaptureWriter(tmp_path, "lane-bad")
    writer._seq_path.write_text("1")
    writer._record_path(1_700_000_000.0).write_bytes(b"not json\n")
    with pytest.raises(ValueError):
        writer.write({"n": 2})
    assert not writer._index_path.exists()  # No index claims the bad payload.


def test_counter_sync_failure_does_not_reuse_visible_allocation(
    tmp_path: Path, monkeypatch
) -> None:
    writer = CaptureWriter(tmp_path, "lane-counter")
    writer.write({"n": 1})
    real_fsync = os.fsync
    failed = False

    def fail_once(fd):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("synthetic counter sync failure")
        return real_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_once)
        with pytest.raises(OSError, match="counter sync failure"):
            writer.write({"n": 2})
    assert failed  # The allocation reached the injected sync boundary.
    assert CaptureWriter(tmp_path, "lane-counter").write({"n": 3})["seq"] == 3
    assert [row["seq"] for row in ledger.iter_jsonl(writer._index_path)] == [1, 3]


def test_two_instances_share_lane_order_without_blocking_another_lane(
    tmp_path: Path,
) -> None:
    first = CaptureWriter(tmp_path, "same")
    second = CaptureWriter(tmp_path, "same")
    other = CaptureWriter(tmp_path, "other")
    jobs = [(first, n) if n % 2 else (second, n) for n in range(1, 11)]
    jobs.append((other, 100))
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda job: job[0].write({"n": job[1]}), jobs))
    assert sorted(row["seq"] for row in results[:-1]) == list(range(1, 11))
    assert [row["seq"] for row in ledger.iter_jsonl(first._index_path)] == list(
        range(1, 11)
    )
    assert results[-1]["seq"] == 1  # The other lane has its own allocation.


def test_bounded_writer_cost_fixture_reports_old_and_new_protocol(
    tmp_path: Path, monkeypatch
) -> None:
    # Ten deterministic envelopes make a steady-state counter sync reduction
    # observable without relying on host writeback timing or a live lane.
    corpus = [{"n": n, "body": "x" * 40} for n in range(10)]
    ts = 1_700_000_000.0
    real_fsync = os.fsync
    syncs = 0
    synced_sizes = 0
    sync_ns = 0

    def measured_fsync(fd):
        nonlocal syncs, synced_sizes, sync_ns
        syncs += 1
        synced_sizes += os.fstat(fd).st_size
        begin = time.perf_counter_ns()
        try:
            return real_fsync(fd)
        finally:
            sync_ns += time.perf_counter_ns() - begin

    monkeypatch.setattr(os, "fsync", measured_fsync)

    def run(label: str, old: bool, batch: bool = False):
        nonlocal syncs, synced_sizes, sync_ns
        root = tmp_path / label
        writer = CaptureWriter(root, "lane", host="fixture-host")
        begin_syncs, begin_bytes, begin_sync_ns = syncs, synced_sizes, sync_ns
        begin = time.perf_counter_ns()
        for n, payload in enumerate(corpus, 1):
            if old:
                # Previous counter protocol with the same high-water work
                # as the merged writer, so only sequence cost differs.
                atomic_publish(
                    writer._seq_path, str(n).encode(), fsync=True, mode=0o600
                )
                record = build_envelope(
                    lane="lane",
                    ts=ts + n,
                    host="fixture-host",
                    seq=n,
                    payload=payload,
                    raw_ref=None,
                )
                path = writer._record_path(ts + n)
                writer._append_with_high_water(path, [record])
                ledger.append_jsonl(
                    writer._index_path,
                    {"ts": ts + n, "seq": n, "file": path.name},
                    fsync=True,
                )
            elif not batch:
                writer.write(payload, ts=ts + n)
        if batch:
            writer.write_batch([(p, ts + n) for n, p in enumerate(corpus, 1)])
        elapsed = time.perf_counter_ns() - begin
        index_bytes = writer._index_path.stat().st_size
        rows = list(ledger.iter_jsonl(writer._record_path(ts + 1)))
        assert [row["payload"] for row in rows] == corpus
        logical_bytes = sum(
            path.stat().st_size
            for path in writer.lane_dir.iterdir()
            if path.is_file() and path.suffix in {".seq", ".jsonl"}
        )
        return (
            syncs - begin_syncs,
            synced_sizes - begin_bytes,
            sync_ns - begin_sync_ns,
            elapsed,
            index_bytes,
            logical_bytes,
        )

    before = run("before", True)
    after = run("after", False)
    batched = run("batched", False, batch=True)
    print(
        f"fixture=10 fixed events; host_pressure=not measured; old={before}; new={after}; batched={batched}; fields=(syncs,synced_size_sum,sync_latency_ns,append_latency_ns,index_bytes,logical_bytes); divide by 10 for per_event"
    )
    day_initialization_syncs = 2  # Publish the empty checkpoint file and its name.
    assert before[0] == 50 + day_initialization_syncs
    assert after[0] == 41 + day_initialization_syncs
    assert batched[0] == 5 + day_initialization_syncs
    assert after[4] == before[4] == batched[4]


def test_recovery_tail_memory_does_not_grow_with_record_count(tmp_path: Path) -> None:
    path = tmp_path / "tail.jsonl"
    record = json.dumps({"ts": 123, "payload": "x" * 1000}).encode() + b"\n"
    with path.open("wb") as handle:
        for _ in range(8192):
            handle.write(record)
    tracemalloc.start()
    try:
        assert _max_ts(path, 0, path.stat().st_size) == 123
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1024 * 1024, f"recovery allocated {peak} bytes"


def test_pending_index_recovery_has_bounded_memory_and_sequence_order(
    tmp_path, monkeypatch
):
    writer = CaptureWriter(tmp_path, "lane")
    count = 30000
    monkeypatch.setattr(writer, "_read_seq", lambda: count)
    monkeypatch.setattr(writer, "_last_indexed_seq", lambda: 0)
    monkeypatch.setattr(writer, "_daily_paths", lambda: [tmp_path / "day.jsonl"])
    monkeypatch.setattr(
        writer,
        "_payload_records",
        lambda path: (
            {"seq": seq, "ts": seq, "payload": "unused"} for seq in range(count, 0, -1)
        ),
    )
    seen = 0
    appends = 0

    def append(path, entries, *, fsync, mode):
        nonlocal seen, appends
        appends += 1
        assert 0 < len(entries) <= RECOVERY_CHUNK
        for entry in entries:
            seen += 1
            assert entry == {"seq": seen, "ts": seen, "file": "day.jsonl"}
        assert fsync
        assert mode == 0o600

    monkeypatch.setattr(ledger, "append_jsonl_records", append)
    tracemalloc.start()
    try:
        writer._recover_unindexed()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert seen == count
    assert appends == -(-count // RECOVERY_CHUNK)  # One sync per chunk.
    assert peak < 4 * 1024 * 1024, f"pending index recovery allocated {peak} bytes"


@pytest.mark.parametrize("failure", ["duplicate-sequence", "malformed-record"])
def test_pending_index_recovery_failure_preserves_index_and_cleans_scratch(
    tmp_path, monkeypatch, failure
):
    import sqlite3
    from tempfile import TemporaryDirectory

    import sinnix_capture.writer as writer_module

    writer = CaptureWriter(tmp_path, "lane")
    writer.write({"original": True}, ts=100)
    before = writer._index_path.read_bytes()
    payload_before = writer._record_path(100).read_bytes()
    monkeypatch.setattr(
        writer_module,
        "TemporaryDirectory",
        lambda **kwargs: TemporaryDirectory(dir=tmp_path, **kwargs),
    )
    monkeypatch.setattr(writer, "_read_seq", lambda: 3)
    monkeypatch.setattr(writer, "_last_indexed_seq", lambda: 0)
    records = [{"seq": 1, "ts": 100}]
    if failure == "duplicate-sequence":
        records.append({"seq": 1, "ts": 200})
        error = sqlite3.IntegrityError
    else:
        records.append({"seq": 2})
        error = KeyError
    monkeypatch.setattr(writer, "_payload_records", lambda path: iter(records))
    with pytest.raises(error):
        writer._recover_unindexed()
    assert writer._index_path.read_bytes() == before
    assert writer._record_path(100).read_bytes() == payload_before
    assert not list(tmp_path.glob("capture-index-recovery-*"))


def test_recovery_tail_honors_exact_byte_window(tmp_path: Path) -> None:
    path = tmp_path / "tail.jsonl"
    prefix = b'{"ts":9999}\n'
    window = b'bad json\n{"ts":true}\n[]\n{"ts":40}\n{"ts":20}'
    path.write_bytes(prefix + window + b'\n{"ts":99999}\n')
    assert _max_ts(path, len(prefix), len(prefix) + len(window)) == 40


@pytest.mark.parametrize("counter_missing", [False, True])
def test_recovery_refuses_unreadable_lane_without_modifying_payloads(
    tmp_path, counter_missing
):
    writer = CaptureWriter(tmp_path, "lane", host="fixture")
    writer.write({"original": True}, ts=1_700_000_000)
    daily = writer._record_path(1_700_000_000)
    before = daily.read_bytes()
    writer._index_path.unlink()
    if counter_missing:
        writer._seq_path.unlink()
    writer.lane_dir.chmod(0o300)  # Known paths work; directory enumeration does not.
    try:
        with pytest.raises(PermissionError):
            writer.write({"new": True}, ts=1_700_000_001)
    finally:
        writer.lane_dir.chmod(0o700)
    assert daily.read_bytes() == before
    assert not writer._index_path.exists()
    if counter_missing:
        assert not writer._seq_path.exists()
    else:
        assert writer._read_seq() == 1
    writer.write({"after_access_restored": True}, ts=1_700_000_002)
    assert [
        json.loads(line)["seq"] for line in writer._index_path.read_text().splitlines()
    ] == [1, 2]


def _index_seqs(writer: CaptureWriter) -> list[int]:
    return [row["seq"] for row in ledger.iter_jsonl(writer._index_path)]


def test_batch_reserves_a_contiguous_range_and_continues_across_instances(
    tmp_path: Path,
) -> None:
    writer = CaptureWriter(tmp_path, "lane", host="h")
    first = writer.write_batch([({"n": n}, 1_700_000_000.0 + n) for n in range(3)])
    assert [e["seq"] for e in first] == [1, 2, 3]
    assert writer._seq_path.read_text() == "3\n"
    assert writer.write({"n": 3})["seq"] == 4
    later = CaptureWriter(tmp_path, "lane", host="h").write_batch(
        [({"n": 4}, None), ({"n": 5}, None)]
    )
    assert [e["seq"] for e in later] == [5, 6]
    assert later[0]["ts"] == later[1]["ts"]  # One call time for unstamped records.
    assert _index_seqs(writer) == [1, 2, 3, 4, 5, 6]
    assert writer.write_batch([]) == []
    assert _index_seqs(writer) == [1, 2, 3, 4, 5, 6]


def test_batch_spanning_days_checkpoints_each_file_once(tmp_path: Path) -> None:
    writer = CaptureWriter(tmp_path, "lane", host="h")
    base = 1_700_000_000.0
    stamps = [base + 30, base + 86_400, base + 10, base + 86_410]
    envelopes = writer.write_batch([({"n": n}, ts) for n, ts in enumerate(stamps)])
    day_one, day_two = writer._record_path(base), writer._record_path(base + 86_400)
    assert [r["seq"] for r in ledger.iter_jsonl(day_one)] == [1, 3]
    assert [r["seq"] for r in ledger.iter_jsonl(day_two)] == [2, 4]
    assert _checkpoints(day_one) == [(day_one.stat().st_size, base + 30)]
    assert _checkpoints(day_two) == [(day_two.stat().st_size, base + 86_410)]
    index = list(ledger.iter_jsonl(writer._index_path))
    assert [(row["seq"], row["file"]) for row in index] == [
        (1, day_one.name),
        (2, day_two.name),
        (3, day_one.name),
        (4, day_two.name),
    ]
    assert [row["ts"] for row in index] == [e["ts"] for e in envelopes]


def test_batch_index_failure_is_recovered_whole_before_the_next_batch(
    tmp_path: Path, monkeypatch
) -> None:
    writer = CaptureWriter(tmp_path, "lane", host="h")
    writer.write({"n": 0}, ts=1_700_000_000.0)
    original = ledger.append_jsonl_records

    def fail_index(path, records, **kwargs):
        if Path(path) == writer._index_path:
            raise OSError("synthetic index failure")
        return original(path, records, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "append_jsonl_records", fail_index)
        with pytest.raises(OSError, match="index failure"):
            writer.write_batch([({"n": n}, 1_700_000_000.0 + n) for n in (1, 2, 3)])
    assert _index_seqs(writer) == [1]
    after = CaptureWriter(tmp_path, "lane", host="h").write_batch(
        [({"n": 4}, 1_700_000_004.0)]
    )
    assert after[0]["seq"] == 5
    assert _index_seqs(writer) == [1, 2, 3, 4, 5]


def test_batch_failure_on_its_second_day_keeps_the_first_and_leaves_a_gap(
    tmp_path: Path, monkeypatch
) -> None:
    """Fails if a partly written batch loses landed records or reuses numbers."""
    writer = CaptureWriter(tmp_path, "lane", host="h")
    base = 1_700_000_000.0
    day_two = writer._record_path(base + 86_400)
    original = ledger.append_jsonl_records

    def fail_day_two(path, records, **kwargs):
        if Path(path) == day_two:
            raise OSError("synthetic payload failure")
        return original(path, records, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "append_jsonl_records", fail_day_two)
        with pytest.raises(OSError, match="payload failure"):
            writer.write_batch(
                [({"n": 1}, base), ({"n": 2}, base + 86_400), ({"n": 3}, base + 1)]
            )
    assert writer.write({"n": 4}, ts=base + 2)["seq"] == 4
    assert _index_seqs(writer) == [1, 3, 4]  # Seq 2 never landed: a gap.
    assert not day_two.exists()


def test_crash_mid_batch_recovers_complete_lines_and_drops_the_torn_one(
    tmp_path: Path,
) -> None:
    """A batch killed while appending: counter synced, payload partly written."""
    writer = CaptureWriter(tmp_path, "lane", host="h")
    base = 1_700_000_000.0
    writer.write({"n": 0}, ts=base)
    path = writer._record_path(base)
    assert writer._reserve_seq(3) == 4
    with path.open("ab") as handle:
        for seq, ts in ((2, base + 500), (3, base + 1)):
            handle.write(json.dumps({"seq": seq, "ts": ts, "payload": {}}).encode())
            handle.write(b"\n")
        handle.write(b'{"seq": 4, "ts": ')
    after = writer.write({"n": 5}, ts=base + 2)
    assert after["seq"] == 5
    assert _index_seqs(writer) == [1, 2, 3, 5]
    assert [r["seq"] for r in ledger.iter_jsonl(path)] == [1, 2, 3, 5]
    assert path.read_bytes().endswith(b"\n")
    # The recovered records' ts is folded into the next checkpoint.
    assert _checkpoints(path)[-1] == (path.stat().st_size, base + 500)
