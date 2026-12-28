import shutil

import numpy as np
import pytest
from sinnix_media.narration import NarrationTake, plan_narration, render_narration


def tone(duration, sr=24000):
    return (
        0.3 * np.sin(2 * np.pi * 220 * np.arange(round(duration * sr)) / sr)
    ).astype(
        np.float32,
    )


def test_trims_exterior_padding_and_keeps_internal_pause():
    audio = np.r_[
        np.zeros(12000), tone(0.2), np.zeros(2400), tone(0.2), np.zeros(12000)
    ]
    plan = plan_narration([NarrationTake(1, 1.0, 2.0, audio)], 4.0)
    (placement,) = plan.placements
    assert not plan.problems
    assert placement.start == 1.0
    assert placement.natural_duration == pytest.approx(0.62)
    assert placement.speed == 1.0
    rendered = render_narration(plan)
    assert rendered.shape == (96000,)
    assert rendered.dtype == np.float32
    assert not rendered[:24000].any()
    assert np.array_equal(rendered[25440:37440], audio[12000:24000])
    assert not rendered[38880:].any()


def test_uses_nearby_slack_and_keeps_a_long_pause():
    takes = [
        NarrationTake("first", 1.0, 1.7, tone(0.9)),
        NarrationTake("second", 1.7, 2.3, tone(0.63)),
        NarrationTake("later", 5.0, 6.0, tone(0.6)),
    ]
    plan = plan_narration(takes, 7.0)
    first, second, later = plan.placements
    assert not plan.problems
    assert first.start < 1.0
    assert second.start - first.end >= 0.11 - 1 / 24000
    assert later.start - second.end >= 2.1
    assert [p.speed for p in plan.placements] == [1.0, 1.0, 1.0]


def test_impossible_fit_identifies_blocking_phrases_and_prevents_render():
    takes = [
        NarrationTake(1, 0.1, 0.5, tone(0.25)),
        NarrationTake(2, 0.8, 1.8, tone(1.4)),
        NarrationTake(3, 1.8, 2.8, tone(1.4)),
        NarrationTake(4, 5.0, 6.0, tone(0.5)),
    ]
    plan = plan_narration(takes, 8.0, max_shift_s=0.0)
    assert [problem.ids for problem in plan.problems] == [(2,), (3,)]
    assert plan.problems[0].required_speed == pytest.approx(1.4)
    with pytest.raises(ValueError, match="needs 1.40x"):
        render_narration(plan)


def test_required_speed_includes_the_pause_between_dense_phrases():
    takes = [
        NarrationTake(1, 0.1, 1.05, tone(0.95)),
        NarrationTake(2, 1.05, 2.0, tone(0.95)),
    ]
    plan = plan_narration(takes, 2.0, max_speed=1.02, max_shift_s=0.0)
    (problem,) = plan.problems
    assert problem.ids == (1, 2)
    assert problem.required_speed == pytest.approx(0.95 / 0.84, rel=1e-4)


def test_feasible_crowding_has_minimum_shared_speed_ceiling():
    takes = [
        NarrationTake(1, 0.0, 1.0, tone(0.95)),
        NarrationTake(2, 1.0, 2.0, tone(1.0)),
    ]
    plan = plan_narration(takes, 2.0, max_shift_s=0.10, min_pause_s=0.2)
    first, second = plan.placements
    assert first.start == 0
    assert second.start - first.end == pytest.approx(0.2, abs=1 / 24000)
    assert second.end == 2.0
    assert max(first.speed, second.speed) == pytest.approx(1.95 / 1.8, abs=1e-4)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg unavailable")
def test_compresses_speech_with_pitch_preserved_and_no_overrun():
    take = NarrationTake(1, 0.1, 1.0, tone(1.08))
    plan = plan_narration([take], 2.0, max_shift_s=0.0)
    (placement,) = plan.placements
    assert placement.speed == pytest.approx(1.2)
    assert placement.end <= 1.0
    audio = render_narration(plan)
    assert not audio[:2400].any()
    assert not audio[24000:].any()
    steady = audio[6000:18000]
    peak = np.abs(np.fft.rfft(steady * np.hanning(len(steady)))).argmax()
    assert peak * 2 == pytest.approx(220, abs=5)


def test_invalid_takes_are_explicit_errors():
    with pytest.raises(ValueError, match="silent"):
        plan_narration([NarrationTake(1, 0.0, 1.0, np.zeros(24000))], 2.0)
    take = NarrationTake(1, 0.0, 1.0, tone(0.5))
    with pytest.raises(ValueError, match="Duplicate"):
        plan_narration([take, take], 2.0)


def test_fit_levels_mixed_rates_and_refuses_replacement(tmp_path):
    import json

    import soundfile as sf
    from sinnix_media.audio import fit
    from sinnix_media.errors import MediaError

    if not shutil.which("ffmpeg"):
        pytest.skip("Mixed input rates require FFmpeg")
    sf.write(tmp_path / "a.wav", tone(0.4) * 0.1, 24000)
    sf.write(tmp_path / "b.wav", tone(0.4, sr=22050), 22050)
    script = tmp_path / "takes.json"
    script.write_text(
        json.dumps(
            [
                {"id": "a", "start": 0.1, "end": 0.6, "wav": "a.wav"},
                {"id": 2, "start": 0.8, "end": 1.3, "wav": "b.wav"},
            ]
        )
    )
    output = tmp_path / "dub"
    fit(script, output, 2.0)
    audio, sr = sf.read(output / "speech.wav")
    assert len(audio) == sr * 2 and sr == 24000
    assert not audio[round(sr * 1.3) :].any()
    assert np.std(audio[3000:10000]) == pytest.approx(
        np.std(audio[20000:26000]), abs=0.001
    )
    assert [r["id"] for r in json.loads((output / "timing.json").read_text())] == [
        "a",
        2,
    ]
    with pytest.raises(MediaError, match="already exists"):
        fit(script, output, 2.0)


def test_unusable_recordings_do_not_publish_a_partial_dub(tmp_path):
    import json

    import soundfile as sf
    from sinnix_media.audio import fit
    from sinnix_media.errors import MediaError

    script, output = tmp_path / "script.json", tmp_path / "out"
    sf.write(tmp_path / "too-long.wav", tone(1.5), 24000)
    for rows in (
        [],
        [{"id": "x", "start": 0, "end": 1, "wav": "missing.wav"}],
        [{"id": "x", "start": 0, "end": 0.3, "wav": "too-long.wav"}],
    ):
        script.write_text(json.dumps(rows))
        with pytest.raises(MediaError):
            fit(script, output, 2.0)
        assert not output.exists()
