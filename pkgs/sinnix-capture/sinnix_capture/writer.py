"""Shared writer every capture lane uses to append sinnix-capture-v1 records.

Layout under ``{capture_root}/{lane}/``:

- ``{lane}-{YYYYMMDD}.jsonl`` -- one daily-rotated file of full envelopes.
- ``{lane}-index.jsonl`` -- sidecar index, one small ``{ts, seq, file}``
  record per record, read by the query surface (query.py) so lane-delta
  queries never have to scan the (potentially large) payload files.
- ``{lane}.seq`` -- persisted monotonic sequence counter, guarded by
  ``{lane}.seq.lock`` so restarts don't reuse a seq number. Its first write
  publishes the name durably; each later batch appends and syncs one line,
  the last number it reserved.
- ``{lane}-{YYYYMMDD}.jsonl.hw`` -- high-water sidecar of a daily file: one
  fixed-width ``HW_FORMAT`` line per batch appended to the file, holding the
  byte offset where the batch ends and the largest ``ts`` of every record up
  to it. ``ts`` is caller-supplied and need not be ordered, but the high
  water is, so a reader binary-searches it to skip a prefix that cannot hold
  its window. A daily file that predates its sidecar never gets one.

A batch (``write_batch``) costs one sync per existing file it touches: the
counter, each daily file and its sidecar, and the index. A new day's empty
sidecar is published before any envelopes so recovery can distinguish an
interrupted first checkpoint from a legacy day with no sidecar. A reserved
number may never be used, and a payload can reach disk before its checkpoint
or its index entry.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from sinnix_lib import ledger
from sinnix_lib.atomic import atomic_publish
from sinnix_lib.capture_checkpoint import HW_FORMAT, HW_WIDTH
from sinnix_lib.layout import capture_lane_path
from sinnix_lib.lock import flock

from .envelope import build_envelope

# Index entries republished per sync when recovering an interrupted batch.
RECOVERY_CHUNK = 1000


def _last_high_water(sidecar: Path) -> tuple[int, float] | None:
    """Last complete checkpoint, dropping a torn trailing write."""
    try:
        size = sidecar.stat().st_size
    except FileNotFoundError:
        return None
    whole = size - size % HW_WIDTH
    if whole != size:
        os.truncate(sidecar, whole)
    if whole == 0:
        return None
    with sidecar.open("rb") as handle:
        handle.seek(whole - HW_WIDTH)
        offset, high = handle.read(HW_WIDTH).split()
    return int(offset), float(high)


def _max_ts(path: Path, start: int, end: int) -> float:
    """Largest ts among records in ``path[start:end]`` (an unindexed tail)."""
    high = float("-inf")
    with path.open("rb") as handle:
        handle.seek(start)
        while handle.tell() < end:
            raw = handle.readline(end - handle.tell())
            if not raw.endswith(b"\n"):
                break
            try:
                ts = json.loads(raw).get("ts")
            except (ValueError, AttributeError):
                continue
            if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                high = max(high, float(ts))
    return high


def _append_high_water(sidecar: Path, end: int, high: float) -> None:
    with sidecar.open("ab") as checkpoint:
        checkpoint.write(HW_FORMAT.format(end, high).encode())
        checkpoint.flush()
        os.fsync(checkpoint.fileno())


def _make_private_directory(path: Path) -> None:
    """Create missing capture parents privately; leave existing homes intact."""
    try:
        path.mkdir(mode=0o700)
    except FileNotFoundError:
        _make_private_directory(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
    except FileExistsError:
        if not path.is_dir():
            raise


class CaptureWriter:
    def __init__(
        self, capture_root: Path | str, lane: str, host: str | None = None
    ) -> None:
        self.lane = lane
        self.host = host or socket.gethostname()
        self.lane_dir = capture_lane_path(capture_root, lane)
        _make_private_directory(self.lane_dir)
        self._seq_path = self.lane_dir / f"{lane}.seq"
        self._seq_lock_path = self.lane_dir / f"{lane}.seq.lock"
        self._index_path = self.lane_dir / f"{lane}-index.jsonl"
        self._append_lock_path = self.lane_dir / f"{lane}.append.lock"

    def _highest_indexed_seq(self) -> int:
        """Largest seq the sidecar index has actually seen.

        The recovery authority when the counter file is unreadable. Falling
        back to 0 instead would restart the sequence and hand out numbers
        already on disk, which is precisely what the counter exists to
        prevent -- a duplicate seq is indistinguishable from a replayed
        record downstream.
        """
        highest = 0
        try:
            with open(self._index_path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        seq = int(json.loads(line)["seq"])
                    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                        continue
                    highest = max(highest, seq)
        except FileNotFoundError:
            # No index yet: 0 is the correct starting point.
            return 0
        except OSError:
            # The index exists but cannot be read (permissions, EIO). Returning
            # 0 here would do exactly what this function exists to prevent:
            # restart the sequence over numbers already on disk. Fail instead.
            raise
        return highest

    def _read_seq(self) -> int:
        """Last complete counter line, or retained evidence if unavailable."""
        try:
            with self._seq_path.open("rb") as handle:
                end = handle.seek(0, 2)
                if not end:
                    return self._highest_retained_seq()
                if self._byte_at(handle, end - 1) == b"\n":
                    end -= 1
                else:
                    # Old counters have one integer without a newline.
                    handle.seek(0)
                    prefix = handle.readline()
                    if b"\n" not in prefix:
                        try:
                            return int(prefix)
                        except ValueError:
                            pass
                    while end and self._byte_at(handle, end - 1) != b"\n":
                        end -= 1
                    if not end:
                        return self._highest_retained_seq()
                    end -= 1
                start = end
                while start and self._byte_at(handle, start - 1) != b"\n":
                    start -= 1
                handle.seek(start)
                return int(handle.read(end - start))
        except FileNotFoundError:
            return self._highest_retained_seq()
        except ValueError:
            return self._highest_retained_seq()

    def _daily_paths(self) -> list[Path]:
        # Path.glob can suppress directory access errors. Recovery must not
        # interpret an unreadable retained archive as an empty one.
        return sorted(
            path
            for path in self.lane_dir.iterdir()
            if path.match(f"{self.lane}-[0-9]*.jsonl")
        )

    def _highest_retained_seq(self) -> int:
        highest = self._highest_indexed_seq()
        for path in self._daily_paths():
            for record in self._payload_records(path):
                highest = max(highest, int(record["seq"]))
        return highest

    @staticmethod
    def _payload_records(path: Path):
        with path.open("rb") as handle:
            for line in handle:
                if not line.endswith(b"\n"):
                    break
                yield json.loads(line)

    def _reserve_seq(self, count: int) -> int:
        """Reserve ``count`` numbers durably; returns the last one."""
        seq = self._read_seq() + count
        try:
            with self._seq_path.open("rb") as handle:
                end = handle.seek(0, 2)
                legacy = not end or self._byte_at(handle, end - 1) != b"\n"
        except FileNotFoundError:
            legacy = True
        if legacy:
            # First publication or conversion of a single-number counter.
            atomic_publish(self._seq_path, f"{seq}\n".encode(), fsync=True, mode=0o600)
        else:
            # The counter name is already durable. One append sync reserves
            # the range before payload work; a later failure leaves a gap.
            fd = os.open(self._seq_path, os.O_WRONLY | os.O_APPEND)
            try:
                data = f"{seq}\n".encode()
                offset = 0
                while offset < len(data):
                    written = os.write(fd, data[offset:])
                    if written <= 0:
                        raise OSError("sequence append wrote no bytes")
                    offset += written
                os.fsync(fd)
            finally:
                os.close(fd)
        return seq

    def _last_indexed_seq(self) -> int:
        """Read the final complete index entry without scanning the sidecar."""
        try:
            with self._index_path.open("rb") as handle:
                end = handle.seek(0, 2)
                while end and self._byte_at(handle, end - 1) != b"\n":
                    end -= 1
                if not end:
                    return 0
                start = end - 1
                while start and self._byte_at(handle, start - 1) != b"\n":
                    start -= 1
                handle.seek(start)
                return int(json.loads(handle.read(end - start))["seq"])
        except FileNotFoundError:
            return 0

    @staticmethod
    def _byte_at(handle, offset: int) -> bytes:
        handle.seek(offset)
        return handle.read(1)

    def _recover_unindexed(self) -> None:
        """Publish retained payloads left by an interrupted index append."""
        counter = self._read_seq()
        last = self._last_indexed_seq()
        if last >= counter:
            return
        # Caller timestamps can rotate back to an earlier day, so filename
        # order is not sequence order. Spill pending projections to task
        # scratch rather than retaining an arbitrarily large recovery in RAM.
        with TemporaryDirectory(prefix="capture-index-recovery-") as scratch:
            with closing(sqlite3.connect(Path(scratch) / "pending.sqlite")) as db:
                db.execute("PRAGMA cache_size = -1024")
                # This private spool is regenerable, never a recovery authority.
                db.execute("PRAGMA synchronous = OFF")
                db.execute(
                    "CREATE TABLE pending (seq INTEGER PRIMARY KEY, entry TEXT NOT NULL)"
                )
                for path in self._daily_paths():
                    for record in self._payload_records(path):
                        seq = record["seq"]
                        if last < seq <= counter:
                            entry = {"ts": record["ts"], "seq": seq, "file": path.name}
                            db.execute(
                                "INSERT INTO pending VALUES (?, ?)",
                                (seq, json.dumps(entry)),
                            )
                # Finish reading and validating inputs before modifying the
                # index. Duplicate sequences refuse ambiguous recovery.
                rows = db.execute("SELECT entry FROM pending ORDER BY seq")
                while chunk := list(islice(rows, RECOVERY_CHUNK)):
                    ledger.append_jsonl_records(
                        self._index_path,
                        [json.loads(entry) for (entry,) in chunk],
                        fsync=True,
                        mode=0o600,
                    )

    def _record_path(self, ts: float) -> Path:
        day = time.strftime("%Y%m%d", time.gmtime(ts))
        return self.lane_dir / f"{self.lane}-{day}.jsonl"

    def write(
        self, payload: dict, raw_ref: str | None = None, ts: float | None = None
    ) -> dict:
        return self.write_batch([(payload, ts)], raw_ref=raw_ref)[0]

    def write_once(self, payload: dict, ts: float, raw_ref: str | None = None) -> dict:
        """Append a captured observation once under its stable ID and time."""
        capture_id = payload.get("capture_id")
        if not isinstance(capture_id, str) or not capture_id:
            raise ValueError("write-once requires a capture_id in the payload")
        with flock(self._seq_lock_path):
            self._recover_unindexed()
            # The observation time fixes the daily file across retries. The
            # payload itself is the receipt, including after a lost HTTP reply.
            path = self._record_path(ts)
            existing = None
            try:
                for record in self._payload_records(path):
                    previous = record["payload"]
                    if (
                        not isinstance(previous, dict)
                        or previous.get("capture_id") != capture_id
                    ):
                        continue
                    if (
                        previous != payload
                        or record["ts"] != ts
                        or record["raw_ref"] != raw_ref
                    ):
                        raise ValueError("capture_id already has another observation")
                    existing = record
                    break
            except FileNotFoundError:
                pass
            if existing is not None:
                self._recover_high_water(path)
                return existing
            return self._append_records_locked([(payload, ts)], raw_ref)[0]

    def write_batch(
        self,
        records: Sequence[tuple[dict, float | None]],
        raw_ref: str | None = None,
    ) -> list[dict]:
        """Append ``(payload, ts)`` records in order; returns their envelopes.

        A ``None`` ts is the time of the call.
        """
        if not records:
            return []
        now = time.time()
        stamped = [(payload, now if ts is None else ts) for payload, ts in records]
        with flock(self._seq_lock_path):
            self._recover_unindexed()
            return self._append_records_locked(stamped, raw_ref)

    def _append_records_locked(
        self, stamped: Sequence[tuple[dict, float]], raw_ref: str | None
    ) -> list[dict]:
        first = self._reserve_seq(len(stamped)) - len(stamped) + 1
        envelopes = [
            build_envelope(
                lane=self.lane,
                ts=ts,
                host=self.host,
                seq=first + n,
                payload=payload,
                raw_ref=raw_ref,
            )
            for n, (payload, ts) in enumerate(stamped)
        ]
        # Timestamps choose the daily file, so one batch can span days.
        by_day: dict[Path, list[dict]] = {}
        for envelope in envelopes:
            by_day.setdefault(self._record_path(envelope["ts"]), []).append(envelope)
        for path, day_envelopes in by_day.items():
            self._append_with_high_water(path, day_envelopes)
        ledger.append_jsonl_records(
            self._index_path,
            [
                {
                    "ts": envelope["ts"],
                    "seq": envelope["seq"],
                    "file": self._record_path(envelope["ts"]).name,
                }
                for envelope in envelopes
            ],
            fsync=True,
            mode=0o600,
        )
        return envelopes

    def _append_with_high_water(self, path: Path, envelopes: list[dict]) -> None:
        sidecar = path.with_name(path.name + ".hw")
        with flock(self._append_lock_path):
            try:
                before = path.stat().st_size
            except FileNotFoundError:
                before = 0
            last = _last_high_water(sidecar)
            if last is None and not sidecar.exists():
                # An old day without a sidecar stays unindexed. Mark new days
                # before writing envelopes so a lost first checkpoint is recoverable.
                if before:
                    ledger.append_jsonl_records(path, envelopes, fsync=True, mode=0o600)
                    return
                atomic_publish(sidecar, b"", fsync=True, exclusive=True)
            offset, high = last if last is not None else (0, float("-inf"))
            if offset < before:
                # A record landed without its checkpoint (a crash between the
                # two appends); fold its ts in before indexing past it.
                high = max(high, _max_ts(path, offset, before))
            ledger.append_jsonl_records(path, envelopes, fsync=True, mode=0o600)
            end = path.stat().st_size
            high = max(high, *(float(envelope["ts"]) for envelope in envelopes))
            _append_high_water(sidecar, end, high)

    def _recover_high_water(self, path: Path) -> None:
        """Restore a managed day's checkpoint on an exact observation retry."""
        sidecar = path.with_name(path.name + ".hw")
        with flock(self._append_lock_path):
            if not sidecar.exists():
                return
            last = _last_high_water(sidecar)
            offset, high = last if last is not None else (0, float("-inf"))
            with path.open("rb") as payload:
                end = payload.seek(0, os.SEEK_END)
                if end <= offset or self._byte_at(payload, end - 1) != b"\n":
                    return
                os.fsync(payload.fileno())
            high = max(high, _max_ts(path, offset, end))
            _append_high_water(sidecar, end, high)
