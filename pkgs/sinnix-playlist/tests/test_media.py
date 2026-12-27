"""Windows of invented sound and picture, and the test of a shared space."""

from __future__ import annotations

import json
import subprocess
import wave

import numpy as np
import pytest
from PIL import Image
from sinnix_playlist import home, library, matching, windows
from sinnix_rank_learn import images
from sinnix_rank_learn.represent import Vectors

RATE = windows.RATE
TIME = np.arange(10 * RATE) / RATE


def clicks(bpm):
    rng = np.random.default_rng(0)
    out = 0.002 * rng.normal(size=len(TIME))
    for beat in np.arange(0, 10, 60 / bpm):
        at = int(beat * RATE)
        n = min(len(out) - at, 2400)
        out[at : at + n] += 0.5 * np.exp(-np.arange(n) / 300) * rng.normal(size=n)
    return out


@pytest.mark.parametrize("bpm", [72, 100, 128])
def test_a_known_tempo_is_found(bpm):
    found = windows.sound_facts(clicks(bpm))
    assert abs(found["tempo"] - bpm) < 1.5
    assert found["beat"] > 0.7


def test_double_time_is_read_as_half_which_the_name_must_not_hide():
    assert abs(windows.sound_facts(clicks(174))["tempo"] - 87) < 1.5


def test_a_low_tone_is_bass_without_a_beat_and_hiss_is_neither():
    tone = windows.sound_facts(0.1 * np.sin(2 * np.pi * 100 * TIME))
    hiss = windows.sound_facts(0.1 * np.random.default_rng(1).normal(size=len(TIME)))
    assert tone["bass"] > 0.99 and hiss["bass"] < 0.02
    assert tone["beat"] < 0.05 and hiss["beat"] < 0.2
    assert tone["loudness"] == pytest.approx(-23, abs=0.1)
    assert hiss["sharpness"] > tone["sharpness"] + 5


def test_silence_has_measurements_and_no_error():
    assert windows.sound_facts(np.zeros(len(TIME)))["beat"] == 0


def test_cuts_are_told_from_movement():
    rng = np.random.default_rng(0)
    scenes = [np.clip(rng.random((54, 96)), 0, 1) for _ in range(4)]
    still = np.stack([s for s in scenes for _ in range(20)])
    assert windows.motion_facts(still)["cuts per minute"] == 18
    drift = np.stack([np.full((54, 96), k / 100) for k in range(80)])
    assert windows.motion_facts(drift) == {"motion": 0.01, "cuts per minute": 0.0}


def test_windows_are_spread_inside_and_never_overlap():
    for seconds in (12, 45, 200, 3000):
        at = windows.starts(seconds)
        assert at and at[0] >= 0 and at[-1] + 10 <= seconds
        assert all(b - a >= 10 for a, b in zip(at, at[1:], strict=False))
    assert windows.starts(9) == []
    assert len(windows.starts(200)) == 6


@pytest.fixture()
def film(tmp_path):
    path = tmp_path / "in" / "film.mkv"
    path.parent.mkdir()
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error"]
        + ["-f", "lavfi", "-i", "testsrc=s=320x180:r=15:d=24"]
        + ["-f", "lavfi", "-i", "sine=f=100:r=48000:d=24", "-shortest"]
        + ["-c:v", "libx264", "-preset", "ultrafast", "-c:a", "flac", str(path)],
        check=True,
    )
    return path


def test_pieces_are_aligned_even_and_the_clip_is_silent(film, tmp_path):
    folder = tmp_path / "out"
    row = windows.cut("video000001", film, folder, 24)
    assert [w["k"] for w in row["windows"]] == [0, 1]
    with wave.open(str(folder / "0.wav")) as sound:
        assert (sound.getnchannels(), sound.getframerate()) == (1, RATE)
        assert sound.getnframes() == 10 * RATE
        data = np.frombuffer(sound.readframes(10 * RATE), "<i2") / 32767
    assert np.sqrt((data**2).mean()) == pytest.approx(windows.LEVEL, rel=0.01)
    streams = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type"]
        + ["-of", "csv=p=0", str(folder / "0.mp4")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert streams == ["video"]
    # The level is even in the file and true in the measurement.
    assert row["windows"][0]["sound"]["loudness"] < -20
    before = (folder / "0.wav").stat().st_mtime_ns
    assert windows.cut("video000001", film, folder, 24) == row
    assert (folder / "0.wav").stat().st_mtime_ns == before


def test_a_summary_names_what_was_measured_and_takes_the_clearest_beat():
    def window(tempo, beat):
        sound = {"loudness": -10.0, "sharpness": 9.0, "tempo": tempo, "beat": beat}
        return {"sound": sound, "picture": {"brightness": 0.5, "motion": 0.1}}

    found = windows.summary({"windows": [window(64, 0.1), window(128, 0.6)]})
    assert found["tempo"] == 128
    assert found["brightness of the video"] == 0.5
    assert "brightness" not in found
    assert windows.summary({"windows": []}) == {}


def test_every_prompt_has_wordings_an_input_and_a_real_measurement():
    window = {
        "sound": windows.sound_facts(clicks(100)),
        "picture": images.picture_features(Image.new("RGB", (64, 36), (9, 99, 200)))
        | windows.motion_facts(np.zeros((8, 54, 96))),
    }
    measured = windows.summary({"windows": [window]}).keys()
    thumbnail = images.picture_features(Image.new("RGB", (64, 36))).keys()
    for question in home.QUESTIONS:
        rows = home.matched_prompts(question)
        seen = [(r["name"], i) for r in rows for i in r["inputs"]]
        assert len(seen) == len(set(seen))
        for row in rows:
            assert len(row["pairs"]) >= 2
            if name := row.get("measured"):
                known = thumbnail if row["inputs"] == ["thumbnail"] else measured
                assert name in known, name
    song = {i for r in home.matched_prompts("song") for i in r["inputs"]}
    assert song == {"sound"}


def test_ids_and_jobs_name_the_same_pieces(tmp_path):
    row = {"windows": [{"k": 0}, {"k": 1}]}
    ids = windows.ids("video000001", row)
    jobs = windows.jobs("video000001", row, tmp_path)
    assert {i for part in ids.values() for i in part} == set(jobs)
    assert {j["slot"] for j in jobs.values()} == {"audio", "image", "video"}
    assert windows.ids("video000001", None) == {}


def test_only_a_file_of_the_right_length_is_the_video(tmp_path):
    a, b, c = "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"
    (tmp_path / a / "original").mkdir(parents=True)
    (tmp_path / a / "original" / "1080p.mp4").touch()
    (tmp_path / a / "dub").mkdir()
    (tmp_path / a / "dub" / "1080p.mp4").touch()
    (tmp_path / f"Name [{b}].webm").touch()
    (tmp_path / "other.mkv").touch()
    (tmp_path / "other.info.json").write_text(json.dumps({"id": c}))
    lengths = {"1080p.mp4": 200.4, f"Name [{b}].webm": 90.0, "other.mkv": 61.5}
    found = library.find(
        [tmp_path],
        {a: {"seconds": 200}, b: {"seconds": 200}, c: {"seconds": 60}},
        lambda path: lengths[path.name],
    )
    assert {k: v.rsplit("/", 2)[-2:] for k, v in found.items()} == {
        a: ["original", "1080p.mp4"],
        c: [tmp_path.name, "other.mkv"],
    }


# The shared space.
def space(link, count=20, seed=0):
    """Sound and frames of `count` videos that share `link` of what they are,
    each kind far away from the other as real models put them."""
    rng = np.random.default_rng(seed)
    parts, table = {}, {}
    for v in range(count):
        ids = {"sound": [], "frames": []}
        whole = rng.normal(size=32)
        for k in range(5):
            moment = whole + rng.normal(size=32)
            for kind, far in (("sound", 40.0), ("frames", -40.0)):
                name = f"{v}:{kind}:{k}"
                own = rng.normal(size=32) * 1.4
                table[name] = far + link * moment + (1 - link) * own
                ids[kind].append(name)
        parts[f"v{v}"] = ids
    return parts, Vectors("m", [], table)


def test_kinds_that_share_a_space_find_each_other_although_they_sit_apart():
    parts, vectors = space(0.8)
    there, back = matching.between_videos(parts, vectors)
    assert there["score"] > 0.95 and there["p"] < 0.01 and back["p"] < 0.01
    assert there["chance_level"] == pytest.approx(0.5, abs=0.02)
    assert matching.within_videos(parts, vectors)["p"] < 0.01


def test_unrelated_kinds_are_not_said_to_meet():
    parts, vectors = space(0.0)
    rows = matching.between_videos(parts, vectors)
    assert all(r["p"] > 0.02 for r in rows)
    said = matching.lines("m", rows, matching.within_videos(parts, vectors))
    assert "not better than chance" in " ".join(said)


def test_a_few_videos_are_not_a_test():
    parts, vectors = space(0.8, count=6)
    assert all("status" in r for r in matching.between_videos(parts, vectors))
    assert "too few" in matching.within_videos(parts, vectors)["status"]
    # A model that only hears has no picture to match a sound with.
    heard = {k: v for k, v in vectors.rows.items() if "sound" in k}
    only = Vectors("m", [], heard)
    said = matching.lines(
        "m", matching.between_videos(parts, only), matching.within_videos(parts, only)
    )
    assert len(said) == 1 and "nothing to match" in said[0]
