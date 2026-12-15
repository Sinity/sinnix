"""Hour-aligned Opus segment writer.

There is no lossless intermediate tier: `pw-record` output is piped directly
into `opusenc` in raw-PCM mode, so Opus itself IS the raw/archive tier.
`opusenc` has no `--application`/`--dtx` command-line flags
(verified against opus-tools v0.2 source, gitlab.xiph.org/xiph/opus-tools);
both are set via `--set-ctl-int <request>=<value>` using the numeric
request/value constants from upstream libopus's opus_defines.h:

    OPUS_SET_APPLICATION_REQUEST = 4000   OPUS_APPLICATION_VOIP  = 2048
    OPUS_SET_DTX_REQUEST         = 4016   OPUS_APPLICATION_AUDIO = 2049

Silence collapses at the codec level through Opus DTX+VBR, independent of
sample rate and bitrate, so this lane needs no gating logic to keep quiet
stretches cheap.

Segment rotation: `opusenc` finalizes a complete, valid Ogg Opus file only
when its stdin reaches EOF, so the natural fsync-on-close point is closing
that stdin pipe. Each segment is written to `<name>.opus.partial` while
`opusenc` owns it; on clean rotation (or shutdown) the writer waits for
`opusenc` to exit, fsyncs the finished file, and renames away the
`.partial` suffix, then fsyncs the containing directory so the rename is
durable. If the recorder is killed mid-hour, the `.partial` file is exactly
the "partial hour survives" crash-safety property the bead asks for --
downstream consumers (the indexer) simply skip anything still named
`*.opus.partial`.
"""

from __future__ import annotations

import calendar
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

SEGMENT_SECONDS = 3600

OPUS_SET_APPLICATION_REQUEST = 4000
OPUS_SET_DTX_REQUEST = 4016
OPUS_APPLICATION_CTL_VALUE = {
    "voip": 2048,
    "audio": 2049,
}


@dataclass(frozen=True)
class ChannelProfile:
    rate: int
    channels: int
    bitrate_kbps: int
    application: str  # "voip" | "audio" -- see OPUS_APPLICATION_CTL_VALUE


# Every channel is an ARCHIVE tier, not an ASR feed: the operator's standing
# requirement is high fidelity, overkill preferred.
#
# Do not lower these toward speech-optimised settings. Loss here is
# irreversible at capture time: a 16 kHz sample rate hard-caps audio bandwidth
# at 8 kHz, discarding everything non-speech in the room -- music, environment,
# the timbre speaker identification and diarization depend on -- before it is
# ever written, and `application="voip"` applies speech-optimised codec modes
# to what is really an ambient recording. Downstream consumers can always
# downsample; nothing can recover a band that was never captured.
#
# Cost is not the constraint: Opus DTX collapses true silence to a couple of
# kbit/s, so a quiet, idle or disconnected device costs almost nothing --
# which is what makes recording every source and every sink at once
# affordable.
DEVICE_RATE = 48000
DEVICE_BITRATE_KBPS = 96
# Used only when a node does not report `audio.channels` (Bluetooth sinks
# often do not until they are running). Over-capturing a mono device as
# stereo wastes a little space; under-capturing a stereo device as mono
# downmixes two channels into one irreversibly.
FALLBACK_DEVICE_CHANNELS = 2


def device_profile(channels: int | None) -> ChannelProfile:
    """Archive profile for one device, at its own channel count (devices.py
    reads it from the node's `audio.channels`)."""
    return ChannelProfile(
        rate=DEVICE_RATE,
        channels=channels if channels and channels > 0 else FALLBACK_DEVICE_CHANNELS,
        bitrate_kbps=DEVICE_BITRATE_KBPS,
        application="audio",
    )


def hour_bucket_start(ts: float) -> float:
    """Wall-clock (UTC) hour boundary at or before ts, as a Unix timestamp."""
    tm = time.gmtime(ts)
    return float(calendar.timegm((tm.tm_year, tm.tm_mon, tm.tm_mday, tm.tm_hour, 0, 0)))


def segment_filename(channel: str, bucket_start_ts: float, part: int = 1) -> str:
    """`audio-<channel>-<UTC hour>.opus`, with a `-pN-` marker on every
    segment of that hour after the first.

    The marker only distinguishes segments; it is allocation order, and
    mtime remains the authority on which part covers which minutes. It
    goes BEFORE the timestamp so the stamp stays the last dash-separated
    component, which is what indexer.segment_start_ts parses.
    """
    stamp = time.strftime("%Y%m%dT%H0000Z", time.gmtime(bucket_start_ts))
    marker = "" if part <= 1 else f"p{part}-"
    return f"audio-{channel}-{marker}{stamp}.opus"


def free_segment_path(output_dir: Path, channel: str, bucket_start_ts: float) -> Path:
    """The first segment path for this channel-hour that no file already
    claims.

    One hour can produce several segments: any restart mid-hour (a device
    replug, a unit restart, a supervisor crash) opens a new one. Without a
    distinct name the finalising rename would silently overwrite the part
    already archived for that hour, which is captured data being destroyed
    rather than appended to.
    """
    part = 1
    while True:
        candidate = output_dir / segment_filename(channel, bucket_start_ts, part)
        partial = candidate.with_suffix(candidate.suffix + ".partial")
        if not candidate.exists() and not partial.exists():
            return candidate
        part += 1


SEGMENT_NAME_RE = re.compile(
    r"^audio-(?P<channel>.+?)-(?:p\d+-)?(?P<stamp>\d{8}T\d{6}Z)\.opus$"
)


def promote_orphan_partials(audio_dir: Path) -> list[Path]:
    """Move `.partial` files left by a dead recorder into the archive.

    Nothing but a live encoder writes that suffix, so any `.partial` present
    before this process opens its first segment belongs to a recorder that
    died -- a crash, a unit restart, an activation. Left alone it stays
    invisible forever: the indexer skips `*.opus.partial` precisely so it
    never reads a file still being written, which means an orphan is captured
    audio that nothing will ever look at. Four such files had been sitting in
    the lake for over a day, one of them 68s of ordinary room audio that
    decodes fine.

    Promoted rather than repaired, because Ogg is a streaming container: a
    segment cut mid-write is missing nothing but its remaining minutes, and
    decodes as-is. It is renamed through `free_segment_path`, so an orphan can
    never land on top of a segment that was archived properly.

    Must be called before any segment is opened; a `.partial` belonging to
    THIS process would otherwise be renamed out from under its own encoder.
    """
    promoted: list[Path] = []
    if not audio_dir.is_dir():
        return promoted
    for partial in sorted(audio_dir.glob("*/*.opus.partial")):
        match = SEGMENT_NAME_RE.match(partial.name.removesuffix(".partial"))
        if match is None:
            continue
        try:
            bucket = float(
                calendar.timegm(time.strptime(match["stamp"], "%Y%m%dT%H%M%SZ"))
            )
        except ValueError:
            continue
        dest = free_segment_path(partial.parent, match["channel"], bucket)
        try:
            partial.rename(dest)
        except OSError:
            continue
        promoted.append(dest)
    return promoted


#: Vorbis comment carrying the wall-clock moment the segment's first PCM
#: chunk arrived, in integer Unix nanoseconds. The filename stamp is only the
#: hour bucket; a recorder that starts at 14:47 still writes a 14:00 name.
CAPTURE_START_TAG = "SINNIX_CAPTURE_START_NS"

#: Header pages are tiny; never read further than this looking for them.
_HEADER_READ_LIMIT = 1 << 16


def _ogg_packets(data: bytes, wanted: int) -> list[bytes]:
    """The first `wanted` complete packets of the first logical stream."""
    packets: list[bytes] = []
    current = bytearray()
    offset = 0
    while len(packets) < wanted and offset + 27 <= len(data):
        if data[offset : offset + 4] != b"OggS":
            break
        count = data[offset + 26]
        table_end = offset + 27 + count
        if table_end > len(data):
            break
        lacing = data[offset + 27 : table_end]
        position = table_end
        for size in lacing:
            current += data[position : position + size]
            position += size
            if size < 255:
                packets.append(bytes(current))
                current = bytearray()
                if len(packets) == wanted:
                    break
        offset = table_end + sum(lacing)
    return packets


def read_capture_start(path: Path) -> float | None:
    """The recorded capture start of a segment, or None when it has none.

    Segments written before the tag existed return None: their absolute start
    cannot be established, and the hour in their name is not it.
    """
    try:
        with path.open("rb") as stream:
            data = stream.read(_HEADER_READ_LIMIT)
    except OSError:
        return None
    packets = _ogg_packets(data, 2)
    if len(packets) < 2 or not packets[1].startswith(b"OpusTags"):
        return None
    tags = packets[1]
    try:
        cursor = 8
        vendor = int.from_bytes(tags[cursor : cursor + 4], "little")
        cursor += 4 + vendor
        count = int.from_bytes(tags[cursor : cursor + 4], "little")
        cursor += 4
        for _ in range(count):
            size = int.from_bytes(tags[cursor : cursor + 4], "little")
            cursor += 4
            field = tags[cursor : cursor + size].decode("utf-8")
            cursor += size
            name, _, value = field.partition("=")
            if name.upper() == CAPTURE_START_TAG:
                return int(value) / 1e9
    except (UnicodeDecodeError, ValueError):
        return None
    return None


def opusenc_argv(
    opusenc_bin: str,
    profile: ChannelProfile,
    output_path: Path,
    started_at: float | None = None,
) -> list[str]:
    comment = (
        []
        if started_at is None
        else ["--comment", f"{CAPTURE_START_TAG}={round(started_at * 1e9)}"]
    )
    return [
        str(opusenc_bin),
        "--quiet",
        "--raw",
        "--raw-rate",
        str(profile.rate),
        "--raw-chan",
        str(profile.channels),
        "--raw-bits",
        "16",
        "--bitrate",
        str(profile.bitrate_kbps),
        "--vbr",
        "--set-ctl-int",
        f"{OPUS_SET_APPLICATION_REQUEST}={OPUS_APPLICATION_CTL_VALUE[profile.application]}",
        "--set-ctl-int",
        f"{OPUS_SET_DTX_REQUEST}=1",
        *comment,
        "-",
        str(output_path),
    ]


def opusenc_argv_builder(
    opusenc_bin: str, profile: ChannelProfile
) -> Callable[[Path, float], list[str]]:
    return lambda output_path, started_at: opusenc_argv(
        opusenc_bin, profile, output_path, started_at
    )


class OpusSegmentWriter:
    """Feeds raw PCM bytes into hour-rotated `opusenc` subprocesses.

    `argv_builder(output_path, started_at) -> argv` is injected so tests can
    substitute a trivial stdin-to-file copier instead of a real `opusenc`
    binary. `started_at` is the arrival time of the segment's first chunk,
    which the encoder records in the file itself.
    """

    def __init__(
        self,
        *,
        output_dir: Path,
        channel: str,
        argv_builder: Callable[[Path, float], list[str]],
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.channel = channel
        self._argv_builder = argv_builder
        self._popen = popen
        self._now = now_fn
        self._proc: subprocess.Popen | None = None
        self._current_bucket: float | None = None
        self._final_path: Path | None = None
        self._partial_path: Path | None = None

    @property
    def is_open(self) -> bool:
        return self._proc is not None

    def _open_segment(self, ts: float) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        bucket = hour_bucket_start(ts)
        final_path = free_segment_path(self.output_dir, self.channel, bucket)
        partial_path = final_path.with_suffix(final_path.suffix + ".partial")
        argv = self._argv_builder(partial_path, ts)
        proc = self._popen(argv, stdin=subprocess.PIPE)
        self._proc = proc
        self._current_bucket = bucket
        self._final_path = final_path
        self._partial_path = partial_path

    def write(self, data: bytes, ts: float | None = None) -> None:
        ts = self._now() if ts is None else ts
        bucket = hour_bucket_start(ts)
        if self._proc is None:
            self._open_segment(ts)
        elif bucket != self._current_bucket:
            self.close()
            self._open_segment(ts)
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write(data)

    def maybe_rotate(self, ts: float) -> Path | None:
        """Rotate on an hour boundary even with no pending data -- otherwise
        a quiet hour (DTX collapses it to near-nothing but the *segment
        file* boundary should still be wall-clock aligned) would bleed into
        the next hour's file."""
        if self._proc is not None and hour_bucket_start(ts) != self._current_bucket:
            return self.close()
        return None

    def close(self) -> Path | None:
        """Finalize the open segment: close stdin, wait for opusenc to exit,
        fsync the finished file and its directory, then atomically drop the
        `.partial` suffix. Returns the finished path, or None if nothing
        was open or the encoder failed (the `.partial` file is left in
        place either way -- never silently discarded)."""
        if self._proc is None:
            return None
        proc = self._proc
        partial_path = self._partial_path
        final_path = self._final_path
        assert partial_path is not None and final_path is not None
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except BrokenPipeError:
            pass
        proc.wait()

        finished_path: Path | None = None
        if proc.returncode == 0 and partial_path.exists():
            fd = os.open(partial_path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(partial_path, final_path)
            dir_fd = os.open(self.output_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            finished_path = final_path

        self._proc = None
        self._current_bucket = None
        self._final_path = None
        self._partial_path = None
        return finished_path
