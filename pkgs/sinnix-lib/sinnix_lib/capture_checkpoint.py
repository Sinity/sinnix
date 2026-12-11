"""Read capture day-file progress from the native post-sync checkpoint."""

from __future__ import annotations

import math
import re
import stat
from pathlib import Path

HW_FORMAT = "{:020d} {:032.9f}\n"
HW_WIDTH = len(HW_FORMAT.format(0, 0.0))


def committed_envelope_time(directory: Path, lane: str) -> tuple[float | None, str]:
    """Return the latest attested time and whether the day file is covered.

    The writer appends the high-water checkpoint after syncing its envelopes.
    A complete checkpoint remains useful during a subsequent interrupted
    append, but it cannot attest the new tail. Neither a lane index nor raw
    asset bytes participate in this reading.
    """
    pattern = re.compile(rf"{re.escape(lane)}-[0-9]{{8}}\.jsonl")
    try:
        latest = max(
            (p for p in directory.iterdir() if pattern.fullmatch(p.name)),
            default=None,
        )
    except FileNotFoundError:
        return None, "lane-missing"
    except OSError:
        return None, "lane-unreadable"
    if latest is None:
        return None, "no-envelope"

    sidecar = latest.with_suffix(".jsonl.hw")
    try:
        if not stat.S_ISREG(sidecar.lstat().st_mode):
            return None, "checkpoint-invalid"
        with sidecar.open("rb") as checkpoint:
            count = checkpoint.seek(0, 2) // HW_WIDTH
            if not count:
                return None, "checkpoint-incomplete"
            checkpoint.seek((count - 1) * HW_WIDTH)
            record = checkpoint.read(HW_WIDTH)
        end, high = record.split()
        offset, stamp = int(end), float(high)
        source = latest.lstat()
        if (
            len(record) != HW_WIDTH
            or not record.endswith(b"\n")
            or not stat.S_ISREG(source.st_mode)
            or not 0 < offset <= source.st_size
            or not math.isfinite(stamp)
        ):
            return None, "checkpoint-invalid"
        with latest.open("rb") as envelopes:
            envelopes.seek(offset - 1)
            if envelopes.read(1) != b"\n":
                return None, "checkpoint-invalid"
    except FileNotFoundError:
        return None, "checkpoint-or-envelope-missing"
    except ValueError:
        return None, "checkpoint-invalid"
    except OSError:
        return None, "checkpoint-unreadable"
    if offset < source.st_size:
        return stamp, "unconfirmed-envelope-tail"
    return stamp, "committed"
