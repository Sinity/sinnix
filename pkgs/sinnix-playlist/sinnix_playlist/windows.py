"""Short aligned pieces of the videos that are already here as files.

Window k of a video is the same ten seconds as sound, as still frames and as a
silent clip, so that what is heard can be compared with what is seen then.
Everything is written to files; nothing is played.
"""

from __future__ import annotations

import json
import subprocess
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from sinnix_lib.atomic import atomic_publish
from sinnix_rank_learn import images

RECIPE = "windows-1"
SECONDS, COUNT, STILLS = 10.0, 6, 3
#: What the encoders in use can read without converting up.
RATE = 48_000
#: Every window is brought to this level, or a recording could be told by its
#: loudness. The true level is kept as a measurement.
LEVEL = 0.08
#: Frames compared for motion: small, grey and eight a second.
SMALL, PER_SECOND = (96, 54), 8


def starts(seconds: float) -> list[float]:
    """Where the windows begin: spread evenly, without the edges."""
    edge = 0.05 * seconds
    room = seconds - 2 * edge
    count = min(COUNT, int(room // SECONDS))
    if count < 1:
        return []
    step = (room - SECONDS) / max(count - 1, 1)
    first = edge if count > 1 else (seconds - SECONDS) / 2
    return [round(first + k * step, 3) for k in range(count)]


def _decode(source: Path, folder: Path, k: int, start: float) -> tuple[bytes, bytes]:
    """All pieces of a window from one pass over the file: sound and small grey
    frames come back, the clip and the stills are written."""
    apart = SECONDS / STILLS
    # The first frame at or after the middle of each third.
    still = f"gte(t\\,{apart / 2:.4f}+{apart:.4f}*selected_n)*lt(selected_n\\,{STILLS})"
    small = folder / f"{k}.grey"
    graph = (
        "[0:v]scale='min(1280,iw)':-2,split=3[still][clip][grey];"
        f"[still]select={still}[stills];"
        "[clip]fps=15,scale='min(854,iw)':-2[clips];"
        f"[grey]fps={PER_SECOND},scale={SMALL[0]}:{SMALL[1]},format=gray[greys]"
    )
    done = subprocess.run(
        ["nice", "-n", "10", "ffmpeg", "-nostdin", "-v", "error", "-y", "-threads", "3"]
        + ["-ss", str(start), "-t", str(SECONDS), "-i", f"file:{source}"]
        + ["-filter_complex", graph]
        + ["-map", "0:a:0", "-ac", "1", "-ar", str(RATE), "-f", "f32le", "pipe:1"]
        # No sound in the clip, or it would say what the sound says.
        + ["-map", "[clips]", "-an", "-c:v", "libx264", "-preset", "veryfast"]
        + ["-crf", "21", "-pix_fmt", "yuv420p", str(folder / f"{k}.mp4")]
        + ["-map", "[stills]", "-fps_mode", "passthrough", "-start_number", "0"]
        + ["-q:v", "2", str(folder / f"{k}-%d.jpg")]
        + ["-map", "[greys]", "-f", "rawvideo", str(small)],
        capture_output=True,
        timeout=300,
    )
    if done.returncode:
        why = done.stderr.decode(errors="replace").strip().splitlines()
        raise RuntimeError(f"{source.name}: {(why or ['ffmpeg failed'])[-1][:200]}")
    grey = small.read_bytes()
    small.unlink()
    return done.stdout, grey


# Measuring.
def sound_facts(sound: np.ndarray) -> dict[str, float]:
    """Plain measurements of ten seconds of mono sound."""
    step = RATE // 100
    blocks = sound[: len(sound) // step * step].reshape(-1, step)
    level = np.sqrt((blocks**2).mean(1))
    tenths = 20 * np.log10(np.sqrt((level.reshape(-1, 10) ** 2).mean(1)) + 1e-6)
    size = 2048
    at = np.arange(0, len(sound) - size, step)
    frames = sound[at[:, None] + np.arange(size)] * np.hanning(size)
    power = np.abs(np.fft.rfft(frames)) ** 2
    hertz = np.fft.rfftfreq(size, 1 / RATE)
    whole = power.sum(0) + 1e-12
    # How much louder each band is than a moment before: beats and notes.
    bands = np.stack(
        [
            power[:, (hertz >= lo) & (hertz < lo * 2)].sum(1)
            for lo in (60, 120, 240, 480, 960, 1920, 3840, 7680)
        ],
        1,
    )
    # Relative to the window's own level, so that quiet music has beats too.
    rise = np.diff(np.log1p(1000 * bands / (bands.mean() + 1e-12)), axis=0)
    onset = np.maximum(rise, 0).sum(1)
    onset = onset - onset.mean()
    lags = np.arange(30, 101)  # 200 down to 60 beats a minute
    scale = (onset**2).sum() + 1e-9
    beat = np.array([(onset[lag:] * onset[:-lag]).sum() for lag in lags]) / scale
    # Half and double the rate fit almost as well. Rates people tap to are
    # preferred, so 174 is read as 87: a tempo here is one up to that factor.
    tempi = 6000 / lags
    best = int(np.argmax(beat * np.exp(-0.5 * (np.log2(tempi / 120) / 0.9) ** 2)))
    return {
        "loudness": round(float(20 * np.log10(np.sqrt((sound**2).mean()) + 1e-6)), 2),
        "loudness range": round(float(np.ptp(np.percentile(tenths, [10, 95]))), 2),
        "bass": round(float(whole[hertz < 150].sum() / whole.sum()), 4),
        "sharpness": round(float(np.log2((hertz * whole).sum() / whole.sum() + 1)), 3),
        "tempo": round(float(tempi[best]), 1),
        "beat": round(float(max(beat[best], 0)), 3),
    }


def motion_facts(clip: np.ndarray) -> dict[str, float]:
    """Movement and cuts in a stack of small grey frames, values 0 to 1."""
    if len(clip) < 2:
        return {}
    change = np.abs(np.diff(clip, axis=0)).mean((1, 2))
    # A cut changes the picture far more than the movement around it.
    usual = np.median(change)
    cuts = int(((change > 0.12) & (change > 4 * usual)).sum())
    return {
        "motion": round(float(usual), 4),
        "cuts per minute": round(cuts * 60 / (len(clip) / PER_SECOND), 1),
    }


# Cutting.
def _cut(source: Path, folder: Path, k: int, start: float) -> dict:
    raw, small = _decode(source, folder, k, start)
    sound = np.frombuffer(raw, "<f4").astype(np.float64)
    whole = int(SECONDS * RATE)
    if len(sound) < 0.99 * whole:
        raise RuntimeError(f"{source.name}: no {SECONDS:g} s of sound at {start:g} s")
    sound = np.pad(sound, (0, max(0, whole - len(sound))))[:whole]
    level = float(np.sqrt((sound**2).mean()))
    even = np.clip(sound * (LEVEL / max(level, 1e-5)), -1, 1)
    with wave.open(str(folder / f"{k}.wav"), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes((even * 32767).round().astype("<i2").tobytes())
    pictures = [images.measure(folder / f"{k}-{n}.jpg") for n in range(STILLS)]
    grey = np.frombuffer(small, np.uint8).reshape(-1, SMALL[1], SMALL[0]) / 255
    picture = {
        key: round(float(np.mean([p[key] for p in pictures])), 4) for key in pictures[0]
    }
    return {
        "k": k,
        "start": start,
        "sound": sound_facts(sound),
        "picture": picture | motion_facts(grey),
    }


def cut(video: str, source: Path, folder: Path, seconds: float) -> dict:
    """Make a video's windows, or read them if this file was cut before."""
    stated = folder / "windows.json"
    source, known = Path(source), source_mark(source)
    if stated.is_file():
        row = json.loads(stated.read_text())
        if row["recipe"] == RECIPE and row["source"] == known:
            return row
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    rows = [_cut(source, folder, k, start) for k, start in enumerate(starts(seconds))]
    row = {"recipe": RECIPE, "video": video, "source": known, "windows": rows}
    atomic_publish(stated, json.dumps(row).encode(), fsync=False, mode=0o600)
    return row


def source_mark(source: Path) -> list:
    stat = Path(source).stat()
    return [str(source), stat.st_size, int(stat.st_mtime)]


def cut_all(files: dict[str, str], videos: dict[str, dict], root: Path, at_once=3):
    """`(video, row or error)` as each video is done."""

    def one(video):
        try:
            return video, cut(
                video, Path(files[video]), root / video, videos[video]["seconds"]
            )
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            return video, error

    with ThreadPoolExecutor(at_once) as pool:
        yield from pool.map(one, files)


#: What the findings call them. "Of the video" keeps them apart from the same
#: measurements of the thumbnail.
SOUND = {
    "sharpness": "sharpness of the sound",
    "beat": "strength of the beat",
}


def summary(row: dict) -> dict[str, float]:
    """Named measurements of the whole video, from its windows."""
    if not row["windows"]:
        return {}
    out = {}
    for part in ("sound", "picture"):
        tables = [w[part] for w in row["windows"]]
        for key in tables[0]:
            name = SOUND.get(key, key) if part == "sound" else f"{key} of the video"
            out[name] = round(float(np.mean([t[key] for t in tables])), 4)
    # Windows can lock on to half or double the beat: the one with the clearest
    # beat decides.
    clear = max(row["windows"], key=lambda w: w["sound"]["beat"])
    return out | {"tempo": clear["sound"]["tempo"]}


def ids(video: str, row: dict | None) -> dict[str, list[str]]:
    """The vector ids of each input made from windows."""
    ks = [w["k"] for w in (row or {}).get("windows", [])]
    if not ks:
        return {}
    base = f"youtube:{video}"
    return {
        "sound": [f"{base}:sound:{k}" for k in ks],
        "frames": [f"{base}:frame:{k}:{n}" for k in ks for n in range(STILLS)],
        "motion": [f"{base}:motion:{k}" for k in ks],
    }


def jobs(video: str, row: dict | None, folder: Path) -> dict[str, dict]:
    """What the shared embedding runner should read for each of those ids."""
    out = {}
    for w in (row or {}).get("windows", []):
        k, base = w["k"], f"youtube:{video}"
        out[f"{base}:sound:{k}"] = {"slot": "audio", "file": str(folder / f"{k}.wav")}
        out[f"{base}:motion:{k}"] = {"slot": "video", "file": str(folder / f"{k}.mp4")}
        for n in range(STILLS):
            out[f"{base}:frame:{k}:{n}"] = {
                "slot": "image",
                "file": str(folder / f"{k}-{n}.jpg"),
            }
    return out
