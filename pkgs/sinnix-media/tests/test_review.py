from __future__ import annotations

import json
import shutil
import subprocess
import wave

import pytest
from sinnix_media import cli
from sinnix_media.errors import MediaError
from sinnix_media.review import review_audio, review_clip


def test_review_requires_a_valid_window_and_new_output(tmp_path):
    media = tmp_path / "media.mp4"
    media.write_bytes(b"existing")
    for start, duration in [(-1, 1), (0, 0), (float("nan"), 2), (0, float("inf"))]:
        with pytest.raises(MediaError):
            review_clip(media, tmp_path / "clip.wav", start, duration)
    with pytest.raises(MediaError, match="exists"):
        review_clip(media, media, 0, 1)
    assert media.read_bytes() == b"existing"


def test_review_clip_actual_media(tmp_path):
    if not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")):
        pytest.skip("requires FFmpeg and FFprobe")
    media = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x90:r=24:d=3",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=330:duration=3",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(media),
        ],
        check=True,
    )
    for suffix in ("mp4", "wav"):
        clip = tmp_path / f"sample.{suffix}"
        cli.run(
            cli.parser().parse_args(
                ["review", str(media), str(clip), "--passage", "1.25-2.25"]
            )
        )
        if suffix == "wav":
            with wave.open(str(clip)) as wav:
                assert wav.getnframes() == wav.getframerate() == 24000
        else:
            streams = json.loads(
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_streams",
                        "-of",
                        "json",
                        str(clip),
                    ]
                )
            )["streams"]
            assert [s["codec_type"] for s in streams] == ["video", "audio"]
            assert int(streams[0]["nb_frames"]) == 24
            assert float(streams[1]["duration"]) == pytest.approx(1.0, abs=0.01)
    missing = tmp_path / "missing.mp4"
    with pytest.raises(MediaError):
        review_clip(media, missing, 10, 2)
    assert not missing.exists()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
@pytest.mark.parametrize("extra", [0, 1, 12345])
def test_complete_review_recovers_every_sample_including_tail(tmp_path, extra):
    import random

    media = tmp_path / "recording.wav"
    data = random.Random(12).randbytes((2 * 15 * 24000 + extra) * 2)
    with wave.open(str(media), "wb") as stream:
        stream.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        stream.writeframes(data)
    folder = tmp_path / "listen"
    args = cli.parser().parse_args(["review", str(media), str(folder)])
    assert cli.run(args)["heard"] is False
    paths = sorted(folder.iterdir())
    assert [int(p.stem) for p in paths] == ([0, 15, 30] if extra else [0, 15])
    joined = bytearray()
    for p in paths:
        assert 4 * ((p.stat().st_size + 2) // 3) < 2**20
        with wave.open(str(p)) as stream:
            assert stream.getframerate() == 24000
            assert stream.getnchannels() == 1
            joined.extend(stream.readframes(stream.getnframes()))
    assert joined == data
    with pytest.raises(MediaError, match="already exists"):
        cli.run(args)
    assert sorted(folder.iterdir()) == paths


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_review_selects_track_and_does_not_publish_failed_decodes(tmp_path):
    media = tmp_path / "multi.mka"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=720:sample_rate=44100:duration=2.5",
            "-map",
            "0:a",
            "-map",
            "1:a",
            "-c:a",
            "flac",
            str(media),
        ],
        check=True,
    )
    out = tmp_path / "windows"
    with pytest.raises(MediaError, match="decode"):
        review_audio(media, out, track=2)
    assert not out.exists()
    assert review_audio(media, out, track=1, seconds=1) == 60000
    decoded = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(media),
            "-map",
            "0:a:1",
            "-ar",
            "24000",
            "-ac",
            "1",
            "-f",
            "s16le",
            "-",
        ]
    )
    samples = bytearray()
    for path in sorted(out.iterdir()):
        with wave.open(str(path)) as w:
            samples.extend(w.readframes(w.getnframes()))
    assert any(samples) and samples == decoded


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg with libopus")
@pytest.mark.parametrize("tail", [0, 1, 12345])
def test_opus_review_windows_decode_independently_with_exact_lengths(tmp_path, tail):
    media = tmp_path / "recording.wav"
    count = 2 * (2 * 24000 + tail)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=720:sample_rate=48000",
            "-af",
            f"atrim=end_sample={count}",
            str(media),
        ],
        check=True,
    )
    folder = tmp_path / "listen"
    assert review_audio(media, folder, seconds=1, codec="opus") == count // 2
    paths = sorted(folder.iterdir())
    expected = [24000, 24000] + ([tail] if tail else [])
    assert [path.name for path in paths] == [
        f"{i:09d}.ogg" for i in range(len(expected))
    ]
    for path, samples in zip(paths, expected, strict=True):
        assert b"OpusHead" in path.read_bytes()[:64]
        # The Opus clock is 48 kHz. Count samples before another resampler,
        # which might buffer input shorter than its filter.
        decoded = subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(path),
                "-f",
                "s16le",
                "-",
            ]
        )
        assert len(decoded) == 2 * samples * 2
        if samples == 24000:
            assert path.stat().st_size < 12000
            assert any(decoded)


def test_review_rejects_unknown_audio_codec(tmp_path):
    output = tmp_path / "listen"
    with pytest.raises(MediaError, match="wav or opus"):
        review_audio(tmp_path / "source", output, codec="flac")
    assert not output.exists()
