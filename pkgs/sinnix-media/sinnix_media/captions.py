"""Turn an approved script into sidecar captions, burn-in and graphics."""

from __future__ import annotations

from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from .ass import (
    DEFAULT_HIGHLIGHT_COLOR,
    PLAY_RES_X,
    PLAY_RES_Y,
    ROLLUP_FONT_SIZE,
    ROLLUP_LEAD_IN_S,
    ROLLUP_MARGIN_V,
    _rollup_lines,
    reading_rates,
    render_ass,
)
from .cues import READING_LEVEL_PROFILES, Cue, compose_cues, write_srt, write_vtt
from .errors import MediaError
from .fonts import CAPTION_FONT, require_font, text_width
from .media import describe, new_directory, run_ffmpeg, write_record
from .script import caption_records, load_script

# Two rolled-up lines in the bottom strip, the active word in blue.
STYLE = {
    "layout": "rollup",
    "reading": "standard",
    "highlight": DEFAULT_HIGHLIGHT_COLOR,
    "slots": 2,
    "lead_in": ROLLUP_LEAD_IN_S,
    "margin": ROLLUP_MARGIN_V,
    "font": CAPTION_FONT,
    "font_size": ROLLUP_FONT_SIZE,
    "audio_events": False,
    "max_line_chars": 62,
}
SAFE_WIDTH = 0.90
FAST_READING = 17.0


def canvas_width(video: Path | None) -> int:
    """The caption canvas has the picture's shape, so letters keep theirs."""
    if video is None:
        return PLAY_RES_X
    picture = next(
        (s for s in describe(video, digest=False)["streams"] if s["type"] == "video"),
        None,
    )
    if picture is None:
        raise MediaError(f"{video} has no picture.")
    across, _, down = picture["pixel_aspect"].partition(":")
    pixel = (
        int(across) / int(down)
        if across.isdigit() and down.isdigit() and int(across) and int(down)
        else 1.0
    )
    return 2 * round(PLAY_RES_Y * picture["width"] * pixel / picture["height"] / 2)


def _ass_records(cues: list[Cue]) -> list[dict[str, Any]]:
    """Give the burn-in the display windows the sidecars already use."""
    return [
        {
            "segment_ids": list(c.segment_ids),
            "kind": c.kind,
            "start": c.start,
            "end": c.end,
            "display_start": c.start,
            "display_end": c.end,
            "speaker": c.speaker,
            "caption_speaker": c.caption_speaker,
            "pl_text": c.text,
            "tokens": list(c.tokens),
        }
        for c in cues
    ]


def make_captions(
    script_path: Path,
    output: Path,
    *,
    video: Path | None = None,
    fonts: Path | None = None,
    threads: int = 4,
) -> dict[str, Any]:
    script = load_script(script_path)
    unknown = set(script.get("style", {})) - set(STYLE)
    if unknown:
        raise MediaError(
            f"Unknown caption style settings: {', '.join(sorted(unknown))}."
        )
    style = {**STYLE, **script.get("style", {})}
    if style["reading"] not in READING_LEVEL_PROFILES or style["layout"] not in {
        "rollup",
        "block",
    }:
        raise MediaError("Unknown reading level or layout.")
    profile = READING_LEVEL_PROFILES[style["reading"]]
    width = canvas_width(video)
    # The average width of Polish text in bold Inter, with room to spare.
    room = int(width * SAFE_WIDTH / (style["font_size"] * 0.42))
    profile = replace(profile, max_line_chars=min(int(style["max_line_chars"]), room))
    font = require_font(style["font"])
    records = caption_records(script)
    cues, warnings = compose_cues(
        records, profile, include_audio_events=style["audio_events"]
    )
    graphics = [{**g, "pl_text": g["text"]} for g in script.get("graphics", [])]
    masks = script.get("masks") or []
    reading = {}
    if style["layout"] == "rollup":
        paced = _ass_records(cues)
        lines = _rollup_lines(paced, paced, profile.max_line_chars)
        _refuse_wide(lines, font, style["font_size"], width)
        rates = sorted(
            reading_rates(lines, profile, style["slots"], style["lead_in"]),
            key=lambda rate: rate[0],
        )
        if rates:
            reading = {
                "lines": len(rates),
                "median_cps": round(rates[len(rates) // 2][0], 1),
                "max_cps": round(rates[-1][0], 1),
            }
        warnings += [
            f"fast: {rate:.1f} characters per second at {line.start:.1f} s: {line.text}"
            for rate, line in rates
            if rate > FAST_READING
        ]

    with new_directory(output) as folder:
        write_vtt(cues, folder / "captions.vtt", profile, onscreen=graphics)
        write_srt(cues, folder / "captions.srt", onscreen=graphics)
        render_ass(
            _ass_records(cues),
            folder / "captions.ass",
            profile=profile,
            onscreen=graphics,
            style=style["layout"],
            slots=style["slots"],
            highlight_color=style["highlight"],
            rollup_lead_in_s=style["lead_in"],
            rollup_margin_v=style["margin"],
            rollup_font_size=style["font_size"],
            caption_masks=masks,
            width=width,
            font=style["font"],
        )
        inputs = {"script": script_path, "font": font}
        if video:
            inputs["video"] = video
            burn(
                video,
                folder / "captions.ass",
                folder / "film.mp4",
                fonts=fonts,
                threads=threads,
            )
        return write_record(
            folder,
            "captions",
            inputs,
            {**style, "canvas": [width, PLAY_RES_Y], "profile": asdict(profile)},
            cues=len(cues),
            reading=reading,
            warnings=warnings,
        )


def _refuse_wide(lines: list[Any], font: Path, size: int, width: int) -> None:
    """Text is never shrunk or squeezed to fit. A long line needs a new break."""
    wide = [
        line for line in lines if text_width(line.text, font, size) > width * SAFE_WIDTH
    ]
    if wide:
        raise MediaError(
            "These caption lines are wider than the picture allows. Break or reword them:\n"
            + "\n".join(f"  {line.start:.1f} s: {line.text}" for line in wide)
        )


def burn(
    video: Path, ass: Path, output: Path, *, fonts: Path | None, threads: int
) -> None:
    """Draw the captions on the picture. Every audio stream is copied unchanged."""

    def quoted(path: Path) -> str:
        return str(path).replace("\\", "\\\\").replace(":", r"\:").replace("'", r"\'")

    graph = f"subtitles='{quoted(ass)}'" + (
        f":fontsdir='{quoted(fonts)}'" if fonts else ""
    )
    run_ffmpeg(
        "-v",
        "error",
        "-xerror",
        "-threads",
        str(threads),
        "-filter_threads",
        "2",
        "-i",
        video,
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-map_metadata",
        "0",
        "-vf",
        graph,
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "18",
        "-threads",
        str(threads),
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        output,
    )
