from __future__ import annotations

import calendar
import json
import os
from pathlib import Path

import pytest

from sinnix_audio_capture import indexer
from sinnix_audio_capture.indexer import (
    SpeechSpan,
    build_index_payload,
    decoded_seconds_from_pcm,
    list_segments,
    observed_span_seconds,
    segment_start_ts,
)


def test_list_segments_skips_partial_and_respects_since(tmp_path: Path):
    channel_dir = tmp_path / "mic"
    channel_dir.mkdir()
    old = channel_dir / "audio-mic-20260812T100000Z.opus"
    new = channel_dir / "audio-mic-20260812T140000Z.opus"
    partial = channel_dir / "audio-mic-20260812T150000Z.opus.partial"
    for p, mtime in ((old, 100), (new, 500), (partial, 900)):
        p.write_bytes(b"x")
        os.utime(p, (mtime, mtime))

    result = list_segments(channel_dir, since_ts=200)
    assert result == [new]


def test_list_segments_missing_dir_returns_empty(tmp_path: Path):
    assert list_segments(tmp_path / "does-not-exist", since_ts=0) == []


def test_segment_start_ts_parses_filename_stamp():
    path = Path("/tmp/audio/mic/audio-mic-20260812T140000Z.opus")
    ts = segment_start_ts(path)
    assert calendar.timegm((2026, 8, 12, 14, 0, 0)) == ts


def test_segment_start_ts_falls_back_for_unparseable_name(tmp_path: Path):
    path = tmp_path / "renamed-file.opus"
    path.write_bytes(b"x")
    mtime = calendar.timegm((2026, 8, 12, 14, 37, 0))
    os.utime(path, (mtime, mtime))
    ts = segment_start_ts(path)
    assert ts == calendar.timegm((2026, 8, 12, 14, 0, 0))


def test_build_index_payload_converts_spans_to_absolute_time():
    payload = build_index_payload(
        channel="mic",
        segment_path=Path("audio-mic-20260812T140000Z.opus"),
        segment_start=1000.0,
        speech_spans=[SpeechSpan(start=1.5, end=3.0), SpeechSpan(start=10.0, end=12.0)],
    )
    assert payload == {
        "kind": "speech-index",
        "channel": "mic",
        "segment": "audio-mic-20260812T140000Z.opus",
        "segment_start": 1000.0,
        "start_basis": "capture",
        "speech_offsets": [
            {"start": 1.5, "end": 3.0},
            {"start": 10.0, "end": 12.0},
        ],
        "speech_spans": [
            {"start": 1001.5, "end": 1003.0},
            {"start": 1010.0, "end": 1012.0},
        ],
    }


def test_payload_without_a_recorded_start_keeps_only_relative_offsets():
    # A recorder that started at 14:47 still names its file 14:00; the
    # bucket must not be presented as when the speech happened.
    payload = build_index_payload(
        channel="mic",
        segment_path=Path("audio-mic-20260812T140000Z.opus"),
        segment_start=None,
        segment_hour=1000.0,
        speech_spans=[SpeechSpan(start=1.5, end=3.0)],
    )
    assert payload["speech_spans"] == []
    assert payload["speech_offsets"] == [{"start": 1.5, "end": 3.0}]
    assert payload["start_basis"] == "unknown"
    assert payload["segment_hour"] == 1000.0


def test_decoded_seconds_from_pcm_counts_s16le_mono_16k():
    # One second of 16kHz mono s16le is 32000 bytes.
    assert decoded_seconds_from_pcm(b"\x00" * 32000) == 1.0
    assert decoded_seconds_from_pcm(b"") == 0.0


def test_observed_span_uses_close_time_minus_start(tmp_path: Path):
    seg = tmp_path / "audio-mic-20260812T140000Z.opus"
    seg.write_bytes(b"x")
    start = calendar.timegm((2026, 8, 12, 14, 0, 0))
    os.utime(seg, (start + 3600, start + 3600))
    assert observed_span_seconds(seg, start) == 3600.0


def test_observed_span_is_none_for_a_part_file(tmp_path: Path):
    # A -pN file's stamp is the hour bucket, not when the recorder restarted,
    # so any span derived from it would overstate the window and report a
    # shortfall that never happened.
    seg = tmp_path / "audio-mic-p2-20260812T140000Z.opus"
    seg.write_bytes(b"x")
    start = calendar.timegm((2026, 8, 12, 14, 0, 0))
    os.utime(seg, (start + 1800, start + 1800))
    assert observed_span_seconds(seg, start) is None


def test_payload_reports_coverage_when_the_span_is_known():
    payload = build_index_payload(
        channel="mic",
        segment_path=Path("audio-mic-20260812T140000Z.opus"),
        segment_start=1000.0,
        speech_spans=[],
        decoded_seconds=3567.9,
        span_seconds=3600.0,
    )
    assert payload["decoded_seconds"] == 3567.9
    assert payload["span_seconds"] == 3600.0
    assert payload["coverage"] == 0.9911


def test_payload_reports_the_sinnix_500c_shortfall_as_near_zero_coverage():
    # The regression this field exists to make visible: an hourly segment
    # holding 37.5s of audio while every other health signal looked fine.
    payload = build_index_payload(
        channel="mic",
        segment_path=Path("audio-mic-20260812T140000Z.opus"),
        segment_start=1000.0,
        speech_spans=[],
        decoded_seconds=37.5,
        span_seconds=3600.0,
    )
    assert payload["coverage"] == 0.0104


def test_payload_omits_coverage_rather_than_inventing_a_denominator():
    payload = build_index_payload(
        channel="mic",
        segment_path=Path("audio-mic-p2-20260812T140000Z.opus"),
        segment_start=1000.0,
        speech_spans=[],
        decoded_seconds=540.0,
        span_seconds=None,
    )
    assert payload["decoded_seconds"] == 540.0
    assert "coverage" not in payload
    assert "span_seconds" not in payload


def _fake_vad(monkeypatch):
    """Neutralize the parts of a pass that need torch and ffmpeg.

    Everything else -- segment listing, the raw_ref the writer records, and
    the skip decision under test -- runs for real, including the actual
    CaptureWriter, because the de-duplication reads the lane files that
    writer produces.
    """
    monkeypatch.setattr(indexer, "_load_model", lambda: object())
    monkeypatch.setattr(
        indexer, "decode_to_pcm16k_mono", lambda _bin, _path: b"\x00" * 32000
    )
    monkeypatch.setattr(indexer, "_speech_spans_for_segment", lambda _model, _pcm: [])


def _write_segment(capture_root: Path, name: str) -> Path:
    channel_dir = capture_root / "audio" / "recording" / "mic"
    channel_dir.mkdir(parents=True, exist_ok=True)
    path = channel_dir / name
    path.write_bytes(b"x")
    return path


def _lane_records(capture_root: Path) -> list[str]:
    lane_dir = capture_root / "audio" / "index"
    return [
        line
        for path in sorted(lane_dir.glob("audio-index-2*.jsonl"))
        for line in path.read_text().splitlines()
        if line.strip()
    ]


def test_index_pass_does_not_reindex_a_segment_it_already_wrote(
    tmp_path: Path, monkeypatch
):
    """The lookback window is not a de-duplicator.

    The timer fires hourly with a 26-hour lookback, so without this every
    pass re-decoded a full day of audio: 4481 records over 431 distinct
    segments in one day on 2026-08-16, with a pass taking longer than the
    interval that triggered it.
    """
    _fake_vad(monkeypatch)
    _write_segment(tmp_path, "audio-mic-20260812T100000Z.opus")

    first = indexer.run_index_pass(capture_root=tmp_path, channels=("mic",), since_ts=0)
    second = indexer.run_index_pass(
        capture_root=tmp_path, channels=("mic",), since_ts=0
    )

    assert first == 1
    assert second == 0
    assert len(_lane_records(tmp_path)) == 1


def test_index_pass_still_indexes_a_segment_it_has_not_seen(
    tmp_path: Path, monkeypatch
):
    """Anti-vacuity for the test above: the skip must be per-segment.

    A de-duplication that skipped everything once the lane was non-empty
    would satisfy the previous test perfectly while silently ending
    indexing forever.
    """
    _fake_vad(monkeypatch)
    _write_segment(tmp_path, "audio-mic-20260812T100000Z.opus")
    indexer.run_index_pass(capture_root=tmp_path, channels=("mic",), since_ts=0)

    _write_segment(tmp_path, "audio-mic-20260812T110000Z.opus")
    added = indexer.run_index_pass(capture_root=tmp_path, channels=("mic",), since_ts=0)

    assert added == 1
    assert len(_lane_records(tmp_path)) == 2


def test_historical_raw_reference_still_suppresses_duplicate_after_rename(
    tmp_path, monkeypatch
):
    import json
    import time

    _fake_vad(monkeypatch)
    segment = _write_segment(tmp_path, "audio-mic-20260812T100000Z.opus")
    original = str(tmp_path / "old-audio" / "mic" / segment.name)
    lane = tmp_path / "audio" / "index"
    lane.mkdir(parents=True)
    stamp = time.strftime("%Y%m%d", time.gmtime())
    (lane / f"audio-index-{stamp}.jsonl").write_text(
        json.dumps({"raw_ref": original}) + "\n"
    )
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "assets": [
                    {
                        "id": "audio",
                        "kind": "collection",
                        "current_path": str(tmp_path / "audio" / "recording"),
                        "previous_paths": [str(tmp_path / "old-audio")],
                    }
                ]
            }
        )
    )
    assert (
        indexer.run_index_pass(
            capture_root=tmp_path, channels=("mic",), since_ts=0, catalog_path=catalog
        )
        == 0
    )


def test_undecodable_segment_is_recorded_once_and_does_not_stop_the_pass(
    tmp_path: Path, monkeypatch
):
    import json
    import subprocess

    _fake_vad(monkeypatch)
    _write_segment(tmp_path, "audio-mic-20260812T100000Z.opus").write_bytes(b"")
    _write_segment(tmp_path, "audio-mic-20260812T110000Z.opus")

    def decode(_bin, path):
        if path.stat().st_size == 0:
            raise subprocess.CalledProcessError(
                183,
                ["ffmpeg"],
                stderr=b"Error opening input files: Invalid data found\n",
            )
        return b"\x00" * 32000

    monkeypatch.setattr(indexer, "decode_to_pcm16k_mono", decode)

    assert (
        indexer.run_index_pass(capture_root=tmp_path, channels=("mic",), since_ts=0)
        == 2
    )
    assert (
        indexer.run_index_pass(capture_root=tmp_path, channels=("mic",), since_ts=0)
        == 0
    )
    records = [json.loads(line) for line in _lane_records(tmp_path)]
    failed = [r for r in records if "decode_error" in json.dumps(r)]
    assert len(records) == 2 and len(failed) == 1
    assert "decoded_seconds" not in json.dumps(failed[0])


def _ogg_page(packet: bytes, sequence: int) -> bytes:
    lacing = [255] * (len(packet) // 255) + [len(packet) % 255]
    return (
        b"OggS"
        + bytes([0, 2 if sequence == 0 else 0])
        + (0).to_bytes(8, "little")
        + (1).to_bytes(4, "little")
        + sequence.to_bytes(4, "little")
        + b"\0\0\0\0"
        + bytes([len(lacing)])
        + bytes(lacing)
        + packet
    )


def _tagged_opus(start_ns: int | None) -> bytes:
    comments = [b"ENCODER=fixture"] + (
        [] if start_ns is None else [f"SINNIX_CAPTURE_START_NS={start_ns}".encode()]
    )
    tags = b"OpusTags" + (7).to_bytes(4, "little") + b"fixture"
    tags += len(comments).to_bytes(4, "little")
    for comment in comments:
        tags += len(comment).to_bytes(4, "little") + comment
    head = b"OpusHead" + bytes(11)
    return _ogg_page(head, 0) + _ogg_page(tags, 1)


def test_capture_start_is_read_from_the_segment_header(tmp_path: Path):
    from sinnix_audio_capture.segment import read_capture_start

    tagged = tmp_path / "tagged.opus"
    tagged.write_bytes(_tagged_opus(1_786_545_000_250_000_000))
    untagged = tmp_path / "untagged.opus"
    untagged.write_bytes(_tagged_opus(None))
    assert read_capture_start(tagged) == pytest.approx(1_786_545_000.25)
    assert read_capture_start(untagged) is None
    assert read_capture_start(tmp_path / "missing.opus") is None


def test_index_pass_uses_the_recorded_capture_start(tmp_path: Path, monkeypatch):
    _fake_vad(monkeypatch)
    monkeypatch.setattr(
        indexer,
        "_speech_spans_for_segment",
        lambda _model, _pcm: [SpeechSpan(start=2.0, end=4.0)],
    )
    capture_root = tmp_path / "capture"
    tagged = _write_segment(capture_root, "audio-mic-20260812T140000Z.opus")
    # 14:47:00 UTC, inside the 14:00 bucket the filename names.
    tagged.write_bytes(_tagged_opus(1_786_545_000 * 10**9 + 2820 * 10**9))
    historical = _write_segment(capture_root, "audio-mic-p2-20260812T140000Z.opus")
    indexer.run_index_pass(
        capture_root=capture_root,
        channels=("mic",),
        since_ts=0,
        ffmpeg_bin="ffmpeg",
    )
    records = {
        json.loads(line)["payload"]["segment"]: json.loads(line)["payload"]
        for line in _lane_records(capture_root)
    }
    started = 1_786_545_000.0 + 2820.0
    assert records[tagged.name]["segment_start"] == started
    assert records[tagged.name]["speech_spans"] == [
        {"start": started + 2.0, "end": started + 4.0}
    ]
    old = records[historical.name]
    assert old["segment_start"] is None and old["speech_spans"] == []
    assert old["speech_offsets"] == [{"start": 2.0, "end": 4.0}]
