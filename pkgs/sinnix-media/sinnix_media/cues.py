"""The cue: the unit shared by sidecar captions and burned-in ASS.

A cue is a sentence or short paragraph of Polish text with:
- speech-time window (`start`, `end`) from the source
- per-word token timings (`tokens`) for karaoke fills and char-proportional
  redistribution
- the upstream segment ids that contributed (`segment_ids`), so high-CPS
  warnings can point back to the translation
- the speaker who produced it

`compose_cues` is the canonical post-translation step. It runs
atomic → merge → pace and returns a list of cues. VTT, SRT and ASS all
iterate this list; none re-read the raw segments.

The merge rule is conservative: only adjacent speech segments from the
SAME speaker can fuse, only when the gap is short, only when the
combined text fits the line/duration/CPS budget. This prevents the
"two speakers in one cue" footgun the original captions.py merge had.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

# ── data ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class CueProfile:
    target_cps: float = 12.0
    warn_cps: float = 14.0
    hard_warn_cps: float = 17.0
    max_line_chars: int = 52
    max_lines: int = 2
    min_duration_s: float = 2.3
    max_duration_s: float = 6.0
    lead_in_s: float = 0.25
    lead_out_s: float = 1.2
    max_merge_gap_s: float = 0.7
    event_lead_in_s: float = 0.1  # pre-pad for audio_event cues
    event_lead_out_s: float = 0.5  # post-pad for audio_event cues
    event_min_duration_s: float = 1.2  # minimum display for audio_event cues
    vtt_settings: str = "line:90% position:50% size:90% align:center"

    @property
    def max_cue_chars(self) -> int:
        return self.max_line_chars * self.max_lines


READING_LEVEL_PROFILES: dict[str, CueProfile] = {
    "standard": CueProfile(),
    "easy": CueProfile(
        target_cps=10.0,
        warn_cps=12.5,
        hard_warn_cps=15.0,
        max_line_chars=48,
        min_duration_s=2.7,
        lead_out_s=1.4,
    ),
    "very-easy": CueProfile(
        target_cps=8.5,
        warn_cps=10.5,
        hard_warn_cps=13.0,
        max_line_chars=44,
        min_duration_s=3.0,
        lead_out_s=1.7,
        max_merge_gap_s=1.0,
    ),
}


@dataclass
class Cue:
    start: float
    end: float
    text: str
    segment_ids: list[int] = field(default_factory=list)
    kind: str = "speech"  # "speech" | "audio_event"
    speaker: str = "speaker_0"
    caption_speaker: str | None = None
    tokens: list[dict[str, Any]] = field(default_factory=list)
    # Speech-normalized variant of `text` for TTS: numbers spelled out with
    # Polish inflection, loanwords/acronyms respelled phonetically
    # ("chip" -> "czip", "EUV" -> "e-u-fał"). Captions always use `text`.
    tts_text: str | None = None

    @property
    def duration(self) -> float:
        return max(self.end - self.start, 0.001)

    @property
    def cps(self) -> float:
        return _visible_len(self.text) / self.duration

    def to_json(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "text": self.text,
            "segment_ids": list(self.segment_ids),
            "kind": self.kind,
            "speaker": self.speaker,
            "caption_speaker": self.caption_speaker,
            "tokens": list(self.tokens),
            "tts_text": self.tts_text,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Cue:
        return cls(
            start=float(d["start"]),
            end=float(d["end"]),
            text=str(d["text"]),
            segment_ids=list(d.get("segment_ids", [])),
            kind=str(d.get("kind", "speech")),
            speaker=str(d.get("speaker", "speaker_0")),
            caption_speaker=d.get("caption_speaker"),
            tokens=list(d.get("tokens", [])),
            tts_text=d.get("tts_text"),
        )


# ── composition ───────────────────────────────────────────────────────────


def compose_cues(
    translated: list[dict[str, Any]],
    profile: CueProfile | None = None,
    include_audio_events: bool = True,
) -> tuple[list[Cue], list[str]]:
    """Run atomic → merge → pace and return (cues, readability warnings).

    include_audio_events=False drops [bracketed] non-speech cues ([laughter],
    [music], …) — the default for the CLI, which keeps captions to spoken words.
    """
    profile = profile or CueProfile()
    from .caption_layout import compose_planned_cues, has_line_plan

    if has_line_plan(translated):
        return compose_planned_cues(
            translated, profile, include_audio_events=include_audio_events
        )
    if not include_audio_events:
        translated = [s for s in translated if s.get("kind", "speech") != "audio_event"]
    atomic = _atomic_cues(sorted(translated, key=lambda s: s["start"]), profile)
    merged = _merge_cues(atomic, profile)
    paced = _pace_without_overlap(merged, profile)
    # Validate the *input* timings before pacing can paper over them: a
    # start>=end segment otherwise surfaces only as a meaningless 10000-CPS
    # readability warning, hiding the real (upstream) cause.
    warnings = _input_timing_warnings(translated) + _readability_warnings(
        paced, profile
    )
    return paced, warnings


def _input_timing_warnings(translated: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for seg in translated:
        sid = seg.get("id", "?")
        start, end = float(seg.get("start", 0.0)), float(seg.get("end", 0.0))
        if end <= start:
            out.append(
                f"hard: segment {sid} has non-positive duration "
                f"(start={start:.2f} >= end={end:.2f}); timing is upstream-broken"
            )
        toks = seg.get("tokens") or []
        if any(float(t["e"]) < float(t["s"]) for t in toks):
            out.append(
                f"warn: segment {sid} has a token with end < start (karaoke timing suspect)"
            )
    return out


def _atomic_cues(segs: Iterable[dict[str, Any]], profile: CueProfile) -> list[Cue]:
    cues: list[Cue] = []
    for seg in segs:
        if seg["kind"] == "audio_event":
            start = max(float(seg["start"]) - profile.event_lead_in_s, 0.0)
            end = max(
                float(seg["end"]) + profile.event_lead_out_s,
                start + profile.event_min_duration_s,
            )
            cues.append(
                Cue(
                    start=start,
                    end=end,
                    text=f"[{str(seg['pl_text']).strip()}]",
                    segment_ids=[seg["id"]],
                    kind="audio_event",
                    speaker=str(seg.get("speaker", "speaker_0")),
                    caption_speaker=seg.get("caption_speaker"),
                    tokens=[],
                )
            )
            continue
        cues.extend(_split_speech(seg, profile))
    return cues


def _split_speech(seg: dict[str, Any], profile: CueProfile) -> list[Cue]:
    text = str(seg["pl_text"]).strip()
    tokens = list(seg.get("tokens") or [])
    speaker = str(seg.get("speaker", "speaker_0"))
    caption_speaker = seg.get("caption_speaker")
    sid = seg["id"]

    if _visible_len(text) <= profile.max_cue_chars or not tokens:
        return [
            Cue(
                start=max(float(seg["start"]) - profile.lead_in_s, 0.0),
                end=float(seg["end"]) + profile.lead_out_s,
                text=_wrap_text(text, profile),
                segment_ids=[sid],
                kind="speech",
                speaker=speaker,
                caption_speaker=caption_speaker,
                tokens=tokens,
            )
        ]

    chunks = _token_chunks(tokens, profile.max_cue_chars)

    cues: list[Cue] = []
    for idx, chunk in enumerate(chunks):
        if not chunk:
            continue
        chunk_text = _tokens_text(chunk)
        start = float(chunk[0]["s"])
        end = float(chunk[-1]["e"])
        if idx == 0:
            start = max(start - profile.lead_in_s, 0.0)
        if idx == len(chunks) - 1:
            end += profile.lead_out_s
        cues.append(
            Cue(
                start=start,
                end=end,
                text=_wrap_text(chunk_text, profile),
                segment_ids=[sid],
                kind="speech",
                speaker=speaker,
                caption_speaker=caption_speaker,
                tokens=list(chunk),
            )
        )
    return cues


# No line may fall below this share of the chunk width the split is aiming
# for. Without a floor the dynamic program will happily strand two words on a
# line of their own whenever punctuation sits there, which is the single most
# distracting thing a caption can do.
MIN_CHUNK_SHARE = 0.55
# How far a line may run over the nominal width to avoid spawning a short one.
CHUNK_STRETCH = 1.12


def _token_chunks(
    tokens: list[dict[str, Any]],
    max_chars: int,
) -> list[list[dict[str, Any]]]:
    """Split tokens into balanced cue-sized chunks at phrase boundaries.

    Greedy fill leaves a one-word tail whenever the text overshoots a chunk
    boundary by a little; balanced splitting keeps every chunk near
    total/n_chunks instead, pays a penalty for breaking anywhere other than
    punctuation, and refuses a chunk below MIN_CHUNK_SHARE of that width.
    A line is allowed to run slightly over the nominal width when that is what
    keeps its neighbour from being a stub. n is small (a record is a sentence
    or two), so the O(n²) dynamic program is free.
    """
    n = len(tokens)
    if n == 0:
        return []
    lengths = [_visible_len(str(t["t"])) for t in tokens]
    prefix = [0]
    for ln in lengths:
        prefix.append(prefix[-1] + ln + 1)  # +1 for the joining space

    def span(i: int, j: int) -> int:
        return prefix[j] - prefix[i] - 1  # visible chars of tokens[i:j]

    total = span(0, n)
    n_chunks = max(1, -(-total // max_chars))
    target = total / n_chunks
    ceiling = max_chars if n_chunks == 1 else int(max_chars * CHUNK_STRETCH)

    def break_penalty(j: int) -> float:
        """Cost of ending a chunk after tokens[j-1]."""
        if j >= n:
            return 0.0
        tail = str(tokens[j - 1]["t"]).rstrip()
        if tail.endswith((".", "?", "!", "…")):
            return 0.0
        if tail.endswith((",", ":", ";", "–", "—")):
            return 60.0
        return 320.0

    def solve(floor: float) -> list[int] | None:
        INF = float("inf")
        best = [INF] * (n + 1)
        prev = [0] * (n + 1)
        best[0] = 0.0
        for j in range(1, n + 1):
            for i in range(j - 1, -1, -1):
                width = span(i, j)
                if width > ceiling and i < j - 1:
                    break  # any earlier i is only wider
                if best[i] == INF:
                    continue
                if width < floor and not (i == 0 and j == n):
                    continue
                over = max(width - max_chars, 0)
                cost = best[i] + (width - target) ** 2 + break_penalty(j) + over**2
                if cost < best[j]:
                    best[j] = cost
                    prev[j] = i
        if best[n] == INF:
            return None
        cuts = [n]
        while cuts[-1] > 0:
            cuts.append(prev[cuts[-1]])
        cuts.reverse()
        return cuts

    floor = target * MIN_CHUNK_SHARE if n_chunks > 1 else 0.0
    cuts = solve(floor) or solve(0.0) or [0, n]
    return [tokens[i:j] for i, j in zip(cuts, cuts[1:], strict=False) if j > i]


def _merge_cues(cues: list[Cue], profile: CueProfile) -> list[Cue]:
    merged: list[Cue] = []
    for cue in cues:
        if (
            not merged
            or cue.kind != "speech"
            or merged[-1].kind != "speech"
            or merged[-1].speaker != cue.speaker  # never cross speaker boundary
            or merged[-1].caption_speaker != cue.caption_speaker
        ):
            merged.append(cue)
            continue

        prev = merged[-1]
        gap = cue.start - prev.end
        if prev.tokens and cue.tokens:
            # Display padding hides a real pause. Joining over it would show
            # the next sentence before anyone says it.
            gap = float(cue.tokens[0]["s"]) - float(prev.tokens[-1]["e"])
        combined_text = (
            f"{prev.text.replace(chr(10), ' ')} {cue.text.replace(chr(10), ' ')}"
        )
        combined_duration = cue.end - prev.start
        combined_cps = _visible_len(combined_text) / max(combined_duration, 0.001)
        if (
            gap <= profile.max_merge_gap_s
            and not set(prev.segment_ids).intersection(cue.segment_ids)
            and _visible_len(combined_text) <= profile.max_cue_chars
            and combined_duration <= profile.max_duration_s
            and combined_cps <= profile.warn_cps
        ):
            prev.end = cue.end
            prev.text = _wrap_text(combined_text, profile)
            prev.segment_ids.extend(cue.segment_ids)
            prev.tokens.extend(cue.tokens)
        else:
            merged.append(cue)
    return merged


def _pace_without_overlap(cues: list[Cue], profile: CueProfile) -> list[Cue]:
    # Re-sort by start: the asymmetric lead-in in _atomic_cues (events vs speech)
    # can reorder cues, and the next-cue cap below assumes start order.
    paced = sorted(
        (
            Cue(
                c.start,
                c.end,
                c.text,
                list(c.segment_ids),
                c.kind,
                c.speaker,
                c.caption_speaker,
                list(c.tokens),
            )
            for c in cues
        ),
        key=lambda c: c.start,
    )
    for i in range(1, len(paced)):
        cue = paced[i]
        if not cue.tokens or cue.start >= float(cue.tokens[0]["s"]):
            continue
        prev = paced[i - 1]
        prev_speech_end = float(prev.tokens[-1]["e"]) if prev.tokens else prev.start
        speech_start = float(cue.tokens[0]["s"])
        cue.start = max(cue.start, min(speech_start, prev_speech_end + 0.05))
    for i, cue in enumerate(paced):
        wanted_end = max(
            cue.start + profile.min_duration_s,
            cue.start
            + min(_visible_len(cue.text) / profile.target_cps, profile.max_duration_s),
            cue.end,
        )
        next_start = paced[i + 1].start if i + 1 < len(paced) else None
        if next_start is not None:
            # No overlap beats minimum dwell for very close micro-turns. Keep a
            # tiny positive duration, but cap below the next cue whenever the
            # next cue is actually later than this cue.
            cap = next_start - 0.05 if next_start > cue.start else cue.start + 0.05
            cue.end = max(cue.start + 0.05, min(wanted_end, cap))
        else:
            cue.end = wanted_end
    return paced


def _readability_warnings(cues: list[Cue], profile: CueProfile) -> list[str]:
    warnings: list[str] = []
    for cue in cues:
        if cue.kind != "speech":
            continue
        severity = (
            "hard"
            if cue.cps > profile.hard_warn_cps
            else "warn"
            if cue.cps > profile.warn_cps
            else None
        )
        if severity:
            ids = ",".join(str(i) for i in dict.fromkeys(cue.segment_ids))
            warnings.append(
                f"{severity}: cue ids {ids} reads at {cue.cps:.1f} CPS "
                f"({_visible_len(cue.text)} chars in {cue.duration:.2f}s)"
            )
    return warnings


# ── VTT writer ────────────────────────────────────────────────────────────


ONSCREEN_VTT_SETTINGS = "line:8% position:50% size:80% align:center"


def write_vtt(
    cues: list[Cue],
    out_path: Path,
    profile: CueProfile | None = None,
    color_speakers: bool = False,
    onscreen: list[dict[str, Any]] | None = None,
) -> None:
    """Write the WebVTT sidecar.

    `onscreen` records (translated slide/terminal text) are emitted as italic
    top-anchored cues so they read as "what is written", not "what is said".
    """
    profile = profile or CueProfile()
    rows = ["WEBVTT", ""]
    speaker_classes = _speaker_classes(cues) if color_speakers else {}
    if speaker_classes:
        rows.extend(
            [
                "STYLE",
                "::cue(.spk0) { color: #7dd3fc; }",
                "::cue(.spk1) { color: #fda4af; }",
                "::cue(.spk2) { color: #86efac; }",
                "::cue(.spk3) { color: #fde68a; }",
                "",
            ]
        )
    blocks: list[tuple[float, float, str, str]] = []
    for cue in cues:
        settings = "" if cue.kind == "audio_event" else f" {profile.vtt_settings}"
        text = _vtt_escape(cue.text)
        cls = speaker_classes.get(cue.caption_speaker or "")
        if cls and cue.kind == "speech":
            text = f"<c.{cls}>{text}</c>"
        blocks.append((cue.start, cue.end, settings, text))
    for rec in onscreen or []:
        blocks.append(
            (
                float(rec["start"]),
                float(rec["end"]),
                f" {ONSCREEN_VTT_SETTINGS}",
                f"<i>{_vtt_escape(str(rec['pl_text']))}</i>",
            )
        )
    for start, end, settings, text in sorted(blocks, key=lambda b: b[0]):
        rows.append(f"{_vtt_time(start)} --> {_vtt_time(end)}{settings}")
        rows.append(text)
        rows.append("")
    out_path.write_text("\n".join(rows), encoding="utf-8")


def write_srt(
    cues: list[Cue],
    out_path: Path,
    onscreen: list[dict[str, Any]] | None = None,
) -> None:
    """Write cues as SubRip (.srt): 1-based index, comma-decimal timestamps,
    no positioning settings. Audio events are bracketed like the VTT path;
    on-screen text is italic, SubRip's only way to mark it as written text."""
    blocks: list[tuple[float, float, str]] = []
    for cue in cues:
        text = cue.text
        if cue.kind == "audio_event" and not text.startswith("["):
            text = f"[{text}]"
        blocks.append((cue.start, cue.end, text))
    for rec in onscreen or []:
        blocks.append(
            (
                float(rec["start"]),
                float(rec["end"]),
                f"<i>{str(rec['pl_text'])}</i>",
            )
        )
    rows: list[str] = []
    for i, (start, end, text) in enumerate(sorted(blocks, key=lambda b: b[0]), start=1):
        rows.append(str(i))
        rows.append(f"{_srt_time(start)} --> {_srt_time(end)}")
        rows.append(text)
        rows.append("")
    out_path.write_text("\n".join(rows), encoding="utf-8")


def _srt_time(t: float) -> str:
    return _clock(t, ",")  # SubRip uses a comma before the milliseconds


# ── VTT/SRT reader ─────────────────────────────────────────────────────────


_TIME_RE = re.compile(r"(\d+):(\d{2}):(\d{2})[.,](\d{3})")


def parse_vtt(path: Path) -> list[Cue]:
    """Parse a WebVTT or SRT file into cues.

    Each block becomes one cue without word timing.
    """
    raw = path.read_text(encoding="utf-8")
    cues: list[Cue] = []
    block_text: list[str] = []
    times: tuple[float, float] | None = None
    next_id = 0

    def flush() -> None:
        nonlocal block_text, times, next_id
        if times is not None and block_text:
            text = "\n".join(block_text).strip()
            if text:
                cues.append(
                    Cue(
                        start=times[0],
                        end=times[1],
                        text=text,
                        segment_ids=[next_id],
                        kind="speech",
                        speaker="speaker_0",
                        tokens=[],
                    )
                )
                next_id += 1
        block_text = []
        times = None

    for raw_line in raw.splitlines():
        line = raw_line.rstrip()
        if not line:
            flush()
            continue
        if "-->" in line:
            ts = _TIME_RE.findall(line)
            if len(ts) >= 2:
                times = (_ts_to_secs(ts[0]), _ts_to_secs(ts[1]))
            continue
        # Skip SRT index lines and VTT header/cue id lines.
        if line.upper().startswith("WEBVTT") or line.isdigit():
            continue
        block_text.append(line)
    flush()
    return cues


def _ts_to_secs(t: tuple[str, str, str, str]) -> float:
    h, m, s, ms = t
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000


# ── helpers ───────────────────────────────────────────────────────────────


def _visible_len(text: str) -> int:
    return len(re.sub(r"\s+", " ", text).strip())


def _wrap_text(text: str, profile: CueProfile) -> str:
    words = text.split()
    if not words:
        return ""
    if _visible_len(text) <= profile.max_line_chars:
        return " ".join(words)

    if profile.max_lines == 2:
        candidates: list[tuple[float, str, str]] = []
        for split in range(1, len(words)):
            left = " ".join(words[:split])
            right = " ".join(words[split:])
            if (
                _visible_len(left) <= profile.max_line_chars
                and _visible_len(right) <= profile.max_line_chars
            ):
                punctuation_bonus = (
                    6.0 if left.endswith((".", "?", "!", ",", ":", ";", "…")) else 0.0
                )
                score = (
                    abs(_visible_len(left) - _visible_len(right)) - punctuation_bonus
                )
                candidates.append((score, left, right))
        if candidates:
            _, left, right = min(candidates, key=lambda item: item[0])
            return f"{left}\n{right}"

    lines = [""]
    for word in words:
        candidate = word if not lines[-1] else f"{lines[-1]} {word}"
        if _visible_len(candidate) <= profile.max_line_chars or not lines[-1]:
            lines[-1] = candidate
        elif len(lines) < profile.max_lines:
            lines.append(word)
        else:
            lines[-1] = f"{lines[-1]} {word}"
    return "\n".join(lines)


def _tokens_text(tokens: list[dict[str, Any]]) -> str:
    return " ".join(str(t["t"]) for t in tokens).strip()


def _clock(t: float, ms_sep: str) -> str:
    """HH:MM:SS<sep>mmm timestamp. ms_sep is '.' for WebVTT, ',' for SubRip."""
    if t < 0:
        t = 0.0
    total_ms = int(round(t * 1000))
    ms = total_ms % 1000
    s = (total_ms // 1000) % 60
    m = (total_ms // 60000) % 60
    h = total_ms // 3600000
    return f"{h:02d}:{m:02d}:{s:02d}{ms_sep}{ms:03d}"


def _vtt_time(t: float) -> str:
    return _clock(t, ".")


def _vtt_escape(text: str) -> str:
    return html.escape(text, quote=False).replace("-->", "--&gt;")


def _speaker_classes(cues: list[Cue]) -> dict[str, str]:
    speakers = sorted(
        {
            str(c.caption_speaker)
            for c in cues
            if c.kind == "speech" and c.caption_speaker
        }
    )
    if len(speakers) < 2:
        return {}
    return {speaker: f"spk{i % 4}" for i, speaker in enumerate(speakers)}
