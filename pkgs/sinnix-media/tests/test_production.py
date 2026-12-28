"""The whole path from an approved script and takes to a finished film."""

import json

import numpy as np
import pytest
import soundfile as sf
from sinnix_media.audio import fit, mix
from sinnix_media.captions import make_captions
from sinnix_media.errors import MediaError
from sinnix_media.media import decode_mono, describe, run_ffmpeg, sha256, stale
from sinnix_media.pack import pack, packets, verify

RATE = 24000


def tone(frequency, seconds, rate=RATE):
    return (
        0.2 * np.sin(2 * np.pi * frequency * np.arange(round(seconds * rate)) / rate)
    ).astype("f4")


def strength(samples, rate, frequency):
    """How much of one frequency is present, whatever its phase."""
    clock = np.exp(-2j * np.pi * frequency * np.arange(len(samples)) / rate)
    return 2 * abs(np.mean(samples * clock))


@pytest.fixture
def takes(tmp_path):
    rows = []
    for name, start in (("a", 1.0), ("b", 4.0)):
        sf.write(tmp_path / f"{name}.wav", tone(1000, 1.0), RATE)
        rows.append(
            {"id": name, "start": start, "end": start + 1.0, "wav": f"{name}.wav"}
        )
    path = tmp_path / "takes.json"
    path.write_text(json.dumps(rows))
    return path


@pytest.fixture
def script(tmp_path):
    path = tmp_path / "script.json"
    path.write_text(
        json.dumps(
            {
                "segments": [
                    {"id": 1, "start": 1.0, "end": 2.0, "text": "Pierwsze zdanie."},
                    {"id": 2, "start": 4.0, "end": 5.0, "text": "Drugie zdanie."},
                ]
            }
        )
    )
    return path


def test_subtitles_alone_keep_the_sound_untouched(footage, script, tmp_path):
    record = make_captions(script, tmp_path / "napisy", video=footage)
    folder = tmp_path / "napisy"
    assert {p.name for p in folder.iterdir()} == {
        "captions.vtt",
        "captions.srt",
        "captions.ass",
        "film.mp4",
        "record.json",
    }
    assert record["cues"] == 2
    assert "Pierwsze zdanie." in (folder / "captions.srt").read_text()
    assert packets(folder / "film.mp4", "a:0") == packets(footage, "a:0")

    def strip(path):
        return np.frombuffer(
            run_ffmpeg(
                "-v",
                "error",
                "-ss",
                "1.5",
                "-i",
                path,
                "-frames:v",
                "1",
                "-vf",
                "crop=640:60:0:270",
                "-pix_fmt",
                "gray",
                "-f",
                "rawvideo",
                "pipe:1",
            ).stdout,
            "u1",
        ).astype(int)

    assert abs(strip(folder / "film.mp4") - strip(footage)).mean() > 5


def test_a_caption_change_leaves_the_recording_current(
    footage, script, takes, tmp_path
):
    make_captions(script, tmp_path / "napisy")
    fit(takes, tmp_path / "glos", 6.0)
    assert stale(tmp_path / "napisy") == [] == stale(tmp_path / "glos")
    script.write_text(script.read_text().replace("Drugie", "Kolejne"))
    assert stale(tmp_path / "napisy") == [f"input script changed: {script}"]
    assert stale(tmp_path / "glos") == []
    sf.write(takes.parent / "b.wav", tone(900, 1.0), RATE)
    assert [p.split(":")[0] for p in stale(tmp_path / "glos")] == [
        "input take b changed"
    ]


def test_the_mix_keeps_ambience_and_restores_chosen_passages(footage, takes, tmp_path):
    fit(takes, tmp_path / "glos", 6.0)
    sf.write(tmp_path / "bed.wav", tone(500, 6.0, 48000), 48000)
    record = mix(
        tmp_path / "glos/speech.wav",
        tmp_path / "miks",
        bed=tmp_path / "bed.wav",
        original=footage,
        keep=[(2.5, 3.5)],
        codec="flac",
    )
    assert record["duration"] == pytest.approx(6.0, abs=0.01)
    assert record["loudness"]["true_peak_dbfs"] < 0
    sound = decode_mono(tmp_path / "miks/mix.flac", 48000)

    def at(second, frequency):
        return strength(
            sound[int(second * 48000) : int((second + 0.4) * 48000)], 48000, frequency
        )

    # Speech over the bed, then the original instead of the bed, then the bed alone.
    assert at(1.3, 1000) > 0.1 and at(1.3, 500) > 0.02 and at(1.3, 300) < 0.003
    assert at(2.8, 300) > 0.02 and at(2.8, 500) < 0.003 and at(2.8, 1000) < 0.003
    assert at(5.4, 500) > 0.05 and at(5.4, 300) < 0.003


def test_a_film_carries_the_new_sound_first_and_the_original_second(
    footage, takes, tmp_path
):
    fit(takes, tmp_path / "glos", 6.0)
    mix(tmp_path / "glos/speech.wav", tmp_path / "miks", bed=footage)
    pack(
        footage,
        tmp_path / "miks/mix.m4a",
        tmp_path / "wydanie",
        language="pol",
        label="Dubbing PL",
        original=footage,
        original_language="eng",
    )
    film = tmp_path / "wydanie/film.mp4"
    facts = verify(
        film, languages=["pol", "eng"], duration=6.0, digest=sha256(film), decode=True
    )
    assert facts["decoded"]
    assert packets(film, "v:0") == packets(footage, "v:0")
    assert packets(film, "a:0") == packets(tmp_path / "miks/mix.m4a", "a:0")
    assert packets(film, "a:1") == packets(footage, "a:0")
    # The wrong language first, a cut film and a damaged file are each refused.
    with pytest.raises(MediaError, match="audio languages"):
        verify(film, languages=["eng", "pol"])
    with pytest.raises(MediaError, match="expected 9"):
        verify(film, duration=9.0)
    damaged = tmp_path / "damaged.mp4"
    data = bytearray(film.read_bytes())
    data[len(data) // 2] ^= 0xFF
    damaged.write_bytes(data)
    with pytest.raises(MediaError, match="digest"):
        verify(damaged, digest=sha256(film))


def test_a_swapped_sound_track_is_refused(footage, tmp_path):
    sf.write(tmp_path / "short.wav", tone(1000, 2.0), RATE)
    with pytest.raises(MediaError, match="does not cover"):
        pack(
            footage,
            tmp_path / "short.wav",
            tmp_path / "wydanie",
            language="pol",
            label="PL",
        )
    assert not (tmp_path / "wydanie").exists()


def test_television_copy_is_h264_with_even_sides(tmp_path):
    odd = tmp_path / "odd.mkv"
    run_ffmpeg(
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=2560x1438:r=10:d=1",
        "-f",
        "lavfi",
        "-i",
        "sine=300:d=1",
        "-c:v",
        "ffv1",
        "-c:a",
        "flac",
        odd,
    )
    with pytest.raises(MediaError, match="--tv"):
        pack(odd, odd, tmp_path / "copy", language="pol", label="PL")
    pack(odd, odd, tmp_path / "tv", language="pol", label="PL", television=True)
    picture = describe(tmp_path / "tv/film.mp4")["streams"][0]
    assert (
        picture["codec"] == "h264"
        and picture["width"] <= 1920
        and picture["height"] % 2 == 0
    )


def test_a_take_that_cannot_fit_is_named(takes, tmp_path):
    rows = json.loads(takes.read_text())
    rows[1]["end"] = 4.2
    rows.append({"id": "c", "start": 4.3, "end": 5.0, "wav": "a.wav"})
    takes.write_text(json.dumps(rows))
    with pytest.raises(MediaError, match="b.*needs"):
        fit(takes, tmp_path / "glos", 5.0)
    assert not (tmp_path / "glos").exists()


def test_an_interrupted_step_leaves_no_result(footage, script, tmp_path, monkeypatch):
    from sinnix_media import captions

    def stopped(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(captions, "burn", stopped)
    with pytest.raises(KeyboardInterrupt):
        make_captions(script, tmp_path / "napisy", video=footage)
    assert {p.name for p in tmp_path.iterdir()} == {"script.json"}


def test_a_finished_result_is_never_overwritten(script, tmp_path):
    make_captions(script, tmp_path / "napisy")
    before = (tmp_path / "napisy/record.json").read_bytes()
    with pytest.raises(MediaError, match="already exists"):
        make_captions(script, tmp_path / "napisy")
    assert (tmp_path / "napisy/record.json").read_bytes() == before
