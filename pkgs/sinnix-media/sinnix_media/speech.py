"""Read a script aloud in its speakers' own voices."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

import soundfile as sf

from . import workers
from .errors import MediaError
from .hearing import listen_first
from .media import new_directory, sha256, write_json, write_record

MODEL = "omnivoice"
SETTINGS = {
    "num_step": 32,
    "guidance_scale": 1.95,
    "position_temperature": 4.6,
    "denoise": True,
    "postprocess_output": True,
    "pad_duration": 0.065,
    "fade_duration": 0.025,
}
SEED = 6427
# Silence after the reference keeps its last sound out of the new line.
PAD = 0.5


def duration(text: str, start: float, end: float) -> float:
    """A calm reading, but never longer than the place it has to fill."""
    return round(max(0.74, min(end - start - 0.03, len(text) / 12.8 + 0.28)), 2)


def _voices(script: dict[str, Any], base: Path) -> tuple[dict[str, Any], list[str]]:
    voices, warnings = {}, []
    for name, voice in script["voices"].items():
        path = base / voice["wav"]
        text = " ".join(str(voice.get("text", "")).split())
        if not path.is_file() or not text:
            raise MediaError(f"Voice {name!r} needs a recording and its exact words.")
        seconds = sf.info(path).duration
        if seconds < 3:
            warnings.append(
                f"voice {name} has only {seconds:.1f} s of reference: hear every line it reads"
            )
        elif seconds > 15:
            warnings.append(
                f"voice {name} has {seconds:.1f} s of reference: 5 to 10 s is enough"
            )
        voices[name] = {
            "wav": str(path.resolve()),
            "text": text,
            "pad": float(voice.get("pad", PAD)),
            "sha256": sha256(path),
        }
    return voices, warnings


def speak(
    script_file: Path, output: Path, *, reuse: Path | None = None, cpu: bool = False
) -> dict[str, Any]:
    """Record every line, or with `reuse` only the lines whose recipe changed."""
    script = json.loads(script_file.read_text(encoding="utf-8"))
    if not script.get("voices") or not script.get("lines"):
        raise MediaError("The script needs voices and lines.")
    voices, warnings = _voices(script, script_file.parent)
    folder, entry = workers.model(MODEL)
    lines, seen = [], set()
    for row in script["lines"]:
        name, voice = row.get("id"), row.get("voice")
        if (
            name in seen
            or isinstance(name, bool)
            or not isinstance(name, (int, str))
            or name == ""
        ):
            raise MediaError(f"Every line needs its own id, not {name!r}.")
        if voice not in voices:
            raise MediaError(
                f"Line {name}: there is no voice {voice!r}. Give every speaker their own."
            )
        seen.add(name)
        start, end = float(row["start"]), float(row["end"])
        text = " ".join(str(row["text"]).split())
        if not text or not 0 <= start < end:
            raise MediaError(f"Line {name} has no text or no valid time.")
        line = {
            "id": name,
            "start": start,
            "end": end,
            "voice": voice,
            "text": text,
            "duration": float(row.get("duration", duration(text, start, end))),
            "seed": int(row.get("seed", SEED)),
        }
        recipe = [
            entry["revision"],
            SETTINGS,
            script.get("language", "pl"),
            text,
            line["duration"],
            line["seed"],
            {k: voices[voice][k] for k in ("text", "pad", "sha256")},
        ]
        line["recipe"] = hashlib.sha256(
            json.dumps(recipe, sort_keys=True).encode()
        ).hexdigest()[:20]
        line["wav"] = f"{line['recipe']}.wav"
        line.update({k: row[k] for k in ("from", "to", "trim") if k in row})
        lines.append(line)
    with new_directory(output) as made:
        # Two speakers can say the same short word with the same recipe.
        wanted = {line["wav"]: line for line in lines}
        if reuse:
            for name in list(wanted):
                if (reuse / name).is_file():
                    shutil.copyfile(reuse / name, made / name)
                    del wanted[name]
        if wanted:
            with tempfile.NamedTemporaryFile(
                "w", suffix=".json", encoding="utf-8"
            ) as plan:
                json.dump(
                    {
                        "output": str(made),
                        "model": str(folder),
                        "cpu": cpu,
                        "settings": SETTINGS,
                        "language": script.get("language", "pl"),
                        "voices": voices,
                        "lines": list(wanted.values()),
                    },
                    plan,
                    ensure_ascii=False,
                )
                plan.flush()
                workers.run("speech", "speak.py", plan.name, gpu=not cpu)
        for line in lines:
            if places := listen_first(made / line["wav"]):
                line["listen_first"] = places
        write_json(made / "takes.json", lines)
        return write_record(
            made,
            "speak",
            {
                "script": script_file,
                **{f"voice {k}": Path(v["wav"]) for k, v in voices.items()},
            },
            {**SETTINGS, "model": MODEL, "revision": entry["revision"]},
            recorded=len(wanted),
            kept=len({r["wav"] for r in lines}) - len(wanted),
            sound="unreviewed",
            listen_first=[r["id"] for r in lines if "listen_first" in r],
            warnings=warnings,
        )
