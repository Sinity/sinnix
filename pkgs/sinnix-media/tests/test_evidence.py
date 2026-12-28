"""Defects that listeners and viewers found in delivered films."""

import json

import numpy as np
import pytest
import soundfile as sf
from sinnix_media import library
from sinnix_media.audio import changes, fit
from sinnix_media.captions import STYLE, canvas_width, make_captions
from sinnix_media.errors import MediaError
from sinnix_media.fonts import require_font, text_width
from sinnix_media.media import run_ffmpeg, write_json
from sinnix_media.narration import spoken_end
from sinnix_media.review import review_passages

RATE = 24000


def sound(seconds, level=0.3):
    return (
        level * np.sin(2 * np.pi * 220 * np.arange(round(seconds * RATE)) / RATE)
    ).astype("f4")


def quiet(seconds):
    return np.zeros(round(seconds * RATE), "f4")


def takes_file(folder, rows):
    path = folder / "takes.json"
    path.write_text(json.dumps(rows))
    return path


# Sound


def test_a_buzz_after_the_sentence_is_removed_and_named(tmp_path):
    sf.write(
        tmp_path / "a.wav", np.concatenate([sound(1.5), quiet(0.4), sound(0.1)]), RATE
    )
    path = takes_file(tmp_path, [{"id": "a", "start": 0.5, "end": 2.6, "wav": "a.wav"}])
    record = fit(path, tmp_path / "fit", 4.0)
    assert record["trimmed"] == ["a"]
    speech, _ = sf.read(tmp_path / "fit/speech.wav")
    assert np.abs(speech[round(1.0 * RATE) : round(1.9 * RATE)]).max() > 0.05
    assert not speech[round(2.3 * RATE) :].any()


@pytest.mark.parametrize(
    "ending",
    [
        np.concatenate(
            [quiet(0.12), sound(0.08, 0.08)]
        ),  # a stop, then the release of a final "k"
        np.concatenate([quiet(0.4), sound(0.6)]),  # a short last word after a pause
    ],
)
def test_a_final_consonant_or_word_is_never_taken_for_residue(ending):
    assert spoken_end(np.concatenate([sound(1.5), ending]), RATE) is None


def test_residue_trimming_can_be_refused_for_one_take(tmp_path):
    sf.write(
        tmp_path / "a.wav", np.concatenate([sound(1.5), quiet(0.4), sound(0.1)]), RATE
    )
    path = takes_file(
        tmp_path, [{"id": "a", "start": 0.5, "end": 2.6, "wav": "a.wav", "trim": False}]
    )
    assert fit(path, tmp_path / "fit", 4.0)["trimmed"] == []


def test_a_stray_first_syllable_can_be_cut_without_touching_the_take(tmp_path):
    sf.write(
        tmp_path / "a.wav", np.concatenate([sound(0.1), quiet(0.3), sound(1.0)]), RATE
    )
    before = (tmp_path / "a.wav").read_bytes()
    path = takes_file(
        tmp_path, [{"id": "a", "start": 0.5, "end": 2.0, "wav": "a.wav", "from": 0.35}]
    )
    fit(path, tmp_path / "fit", 3.0)
    row = json.loads((tmp_path / "fit/timing.json").read_text())[0]
    assert row["natural_duration"] == pytest.approx(1.0, abs=0.08)
    assert (tmp_path / "a.wav").read_bytes() == before
    path = takes_file(
        tmp_path, [{"id": "a", "start": 0.5, "end": 2.0, "wav": "a.wav", "to": 9}]
    )
    with pytest.raises(MediaError, match="outside"):
        fit(path, tmp_path / "other", 3.0)


def test_a_long_take_is_reported_instead_of_sped_up(tmp_path):
    sf.write(tmp_path / "a.wav", sound(1.9), RATE)
    path = takes_file(
        tmp_path,
        [
            {"id": "a", "start": 0.0, "end": 1.0, "wav": "a.wav"},
            {"id": "b", "start": 1.2, "end": 3.3, "wav": "a.wav"},
        ],
    )
    with pytest.raises(MediaError, match="Shorten their text or record them again"):
        fit(path, tmp_path / "fit", 4.0)


def test_retakes_name_exactly_what_to_hear_again(tmp_path):
    for name in ("a", "b", "c"):
        sf.write(tmp_path / f"{name}.wav", sound(1.0), RATE)
    rows = [
        {"id": n, "start": s, "end": s + 1.2, "wav": f"{n}.wav"}
        for n, s in (("a", 1.0), ("b", 5.0), ("c", 9.0))
    ]
    fit(takes_file(tmp_path, rows), tmp_path / "one", 12.0)
    assert changes(tmp_path / "one", tmp_path / "one") == []
    sf.write(tmp_path / "b2.wav", sound(0.9), RATE)
    rows[1]["wav"] = "b2.wav"
    fit(takes_file(tmp_path, rows), tmp_path / "two", 12.0)
    found = changes(tmp_path / "one", tmp_path / "two")
    assert [row["ids"] for row in found] == [["b"]]
    assert found[0]["start"] < 5.0 and found[0]["end"] > 6.0
    assert review_passages(tmp_path / "two/speech.wav", found, tmp_path / "listen") == 1
    clip = sf.info(next((tmp_path / "listen").iterdir()))
    assert clip.duration == pytest.approx(found[0]["end"] - found[0]["start"], abs=0.05)


# Captions


def picture(path, size):
    run_ffmpeg(
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=gray:s={size}:r=25:d=3",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:d=3",
        "-shortest",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        path,
    )
    return path


def script(folder, **more):
    path = folder / "script.json"
    path.write_text(
        json.dumps(
            {
                "segments": [
                    {"id": 1, "start": 0.3, "end": 2.6, "text": "Mamo, nie śpij."}
                ],
                **more,
            }
        )
    )
    return path


def dark(path, size):
    """Bounding box of the black caption panel in a frame of the finished film."""
    w, h = map(int, size.split("x"))
    raw = run_ffmpeg(
        "-v",
        "error",
        "-ss",
        "2",
        "-i",
        path,
        "-frames:v",
        "1",
        "-pix_fmt",
        "gray",
        "-f",
        "rawvideo",
        "pipe:1",
    ).stdout
    rows, cols = np.nonzero(np.frombuffer(raw, "u1").reshape(h, w) < 40)
    return cols.min(), cols.max(), rows.min(), rows.max()


@pytest.mark.parametrize("size", ["1920x1080", "1080x1080", "1440x1080"])
def test_letters_keep_their_shape_and_the_picture_keeps_its_size(tmp_path, size):
    film = picture(tmp_path / "in.mp4", size)
    make_captions(script(tmp_path), tmp_path / "out", video=film)
    left, right, top, bottom = dark(tmp_path / "out/film.mp4", size)
    w, h = map(int, size.split("x"))
    # The same words make the same panel on every picture shape.
    expected = text_width(
        "Mamo, nie śpij.", require_font(STYLE["font"]), STYLE["font_size"]
    )
    # Five pixels of border on each side, and the space that delays the first word.
    assert right - left == pytest.approx(expected + 23, abs=8)
    assert abs((left + right) / 2 - w / 2) < 9
    assert h - 80 < bottom < h - 40 and top > h * 0.85


def test_a_line_wider_than_the_picture_is_refused(tmp_path):
    long = "Najnieprawdopodobniejszych przedsiębiorstw międzynarodowych los"
    path = tmp_path / "script.json"
    path.write_text(
        json.dumps(
            {
                "segments": [{"id": 1, "start": 0, "end": 5, "text": long}],
                "lines": [long],
                "style": {"font_size": 80},
            }
        )
    )
    with pytest.raises(MediaError, match="wider than the picture"):
        make_captions(path, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_a_missing_font_is_an_error_not_a_substitute(tmp_path):
    with pytest.raises(MediaError, match="not installed"):
        require_font("No Such Family")
    assert require_font(STYLE["font"]).is_file()


def test_reading_speed_counts_the_time_a_line_stays_visible(tmp_path):
    segments = [
        {"id": i, "start": i * 1.0, "end": i + 0.95, "text": "Dwadzieścia jeden zna"}
        for i in range(6)
    ]
    path = tmp_path / "script.json"
    path.write_text(
        json.dumps({"segments": segments, "lines": [s["text"] for s in segments]})
    )
    record = make_captions(path, tmp_path / "out")
    # 21 characters a second as cues, half that while two lines are on screen.
    assert record["reading"]["median_cps"] == pytest.approx(10.5, abs=0.3)
    assert not any(w.startswith("fast") for w in record["warnings"])


def test_canvas_follows_the_picture(tmp_path):
    assert canvas_width(None) == 1920
    assert canvas_width(picture(tmp_path / "square.mp4", "720x720")) == 1080


# Drive


def test_a_drive_gets_1080p(tmp_path):
    write_json(tmp_path / "manifest.json", {})
    title = {
        "id": "film",
        "author": "A",
        "title": "B",
        "editions": [
            {
                "id": "napisy",
                "label": "PL",
                "file": "x.mp4",
                "bytes": 1,
                "sha256": "0",
                "resolution": "4K",
            }
        ],
    }
    loaded = library.load
    library.load = lambda root: {"titles": [title]}
    try:
        with pytest.raises(MediaError, match="Drive copies are 1080p"):
            library.export(tmp_path, "film", "napisy", tmp_path)
    finally:
        library.load = loaded
