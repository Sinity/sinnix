import json
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from sinnix_media import hearing, speech, workers
from sinnix_media.errors import MediaError


@pytest.fixture
def studio(tmp_path, monkeypatch):
    sf.write(tmp_path / "ref.wav", np.full(24000 * 5, 0.1), 24000)
    script = {"voices": {"anna": {"wav": "ref.wav", "text": "To są jej dokładne słowa."}},
              "lines": [{"id": 1, "start": 0, "end": 4, "voice": "anna", "text": "Dzień dobry."},
                        {"id": 2, "start": 5, "end": 9, "voice": "anna", "text": "Zaczynamy."}]}
    calls = []

    def record(_worker, _program, plan_file, *, gpu):
        plan = json.loads(Path(plan_file).read_text())
        calls.append([line["id"] for line in plan["lines"]])
        for line in plan["lines"]:
            sf.write(Path(plan["output"]) / line["wav"], np.full(2400, 0.1), 24000)

    monkeypatch.setattr(workers, "run", record)
    monkeypatch.setattr(workers, "model", lambda _name: (tmp_path, {"revision": "r1"}))

    def speak(name, **options):
        (tmp_path / "script.json").write_text(json.dumps(script))
        return speech.speak(tmp_path / "script.json", tmp_path / name, **options)

    return script, calls, speak, tmp_path


def test_a_revision_records_only_the_changed_line(studio):
    script, calls, speak, folder = studio
    speak("one")
    script["lines"][1]["seed"] = 7
    speak("two", reuse=folder / "one")
    assert calls == [[1, 2], [2]]
    first, second = (json.loads((folder / n / "takes.json").read_text()) for n in ("one", "two"))
    assert first[0]["wav"] == second[0]["wav"] and first[1]["wav"] != second[1]["wav"]
    assert all((folder / "two" / row["wav"]).is_file() for row in second)


def test_a_new_reference_records_every_line_again(studio):
    _, calls, speak, folder = studio
    speak("one")
    sf.write(folder / "ref.wav", np.full(24000 * 5, 0.2), 24000)
    speak("two", reuse=folder / "one")
    assert calls == [[1, 2], [1, 2]]


def test_every_speaker_needs_their_own_reference(studio):
    script, _, speak, _ = studio
    script["lines"][0]["voice"] = "guest"
    with pytest.raises(MediaError, match="guest"):
        speak("one")


def test_reading_time_fits_its_place():
    assert speech.duration("Tak.", 0, 5) == 0.74
    assert speech.duration("a" * 128, 0, 20) == 10.28
    assert speech.duration("a" * 128, 0, 6) == 5.97


def _record(folder, **changes):
    sf.write(folder / "film.wav", np.full(24000 * 4, 0.1), 24000)
    record = {"sha256": "",
              "listener": {"model": "listener", "session": "s"}, "probe": "probe/probe.json",
              "heard": [[0, 4]], "findings": []}
    record.update(changes)
    (folder / "heard.json").write_text(json.dumps(record))
    return folder / "film.wav", folder / "heard.json"


def _tones(folder):
    audio, rate = sf.read(folder / "probe/probe.wav")
    answer = ""
    for i in range(hearing.LENGTH):
        part = audio[int((0.5 + i * 0.6) * rate):int((0.85 + i * 0.6) * rate)]
        answer += "H" if np.abs(np.fft.rfft(part)).argmax() / 0.35 > 800 else "L"
    return answer


def test_only_a_complete_hearing_counts(tmp_path):
    from sinnix_media.media import sha256
    hearing.make_probe(tmp_path / "probe")
    film, record = _record(tmp_path)
    digest = sha256(film)
    film, record = _record(tmp_path, sha256=digest)
    assert hearing.listening_state(film, record)["status"] == "unreviewed"
    hearing.answer_probe(tmp_path / "probe", _tones(tmp_path))
    assert hearing.listening_state(film, record)["status"] == "heard"
    assert hearing.listening_state(film, None)["status"] == "unreviewed"
    for change in ({"heard": [[0, 2]]}, {"sha256": "0" * 64}, {"listener": {}},
                   {"findings": [{"start": 1, "note": "clipped"}]}):
        film, record = _record(tmp_path, **{"sha256": digest, **change})
        assert hearing.listening_state(film, record)["status"] == "unreviewed", change


def test_a_guessed_probe_fails_and_cannot_be_retried(tmp_path):
    hearing.make_probe(tmp_path / "probe")
    wrong = _tones(tmp_path).translate(str.maketrans("LH", "HL"))
    with pytest.raises(MediaError, match="does not reach"):
        hearing.answer_probe(tmp_path / "probe", wrong)
    with pytest.raises(MediaError, match="already answered"):
        hearing.answer_probe(tmp_path / "probe", _tones(tmp_path))
