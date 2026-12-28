"""Select source-language YouTube captions, never an implicit translation.

A track's display label (including 'en') is not provenance. yt-dlp may expose
English translated from another language's auto-dub under that key. Inspect
lang/tlang in the actual timedtext URL; use original English for English audio.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit


@dataclass(frozen=True)
class SourceCaptionTrack:
    label: str
    kind: str
    language: str
    url: str
    ext: str

    def provenance(self) -> dict[str, str | bool]:
        """Persist provenance without retaining expiring signed query strings."""
        return {
            "label": self.label,
            "kind": self.kind,
            "underlying_language": self.language,
            "format": self.ext,
            "is_machine_translation": False,
        }


def select_source_caption(
    metadata: Mapping[str, Any],
    language: str = "en",
    *,
    ext: str = "json3",
) -> SourceCaptionTrack:
    """Prefer native manual captions, then native ASR; reject auto-translation.

    The requested language must match the supplied video's audio. Selection
    does not prove ASR accuracy or synchronization; those are separate checks.
    No fallback to 'whatever English-looking track exists' is permitted.
    """
    requested = language.casefold().replace("_", "-").split("-")[0]
    if not requested:
        raise ValueError("Source audio language must be specified")
    candidates: list[tuple[tuple[int, int, str], SourceCaptionTrack]] = []
    for kind, key in [("manual", "subtitles"), ("automatic", "automatic_captions")]:
        tracks = metadata.get(key) or {}
        for label, formats in tracks.items():
            for fmt in formats or []:
                url = fmt.get("url") or ""
                if fmt.get("ext") != ext or not url:
                    continue
                query = parse_qs(urlsplit(url).query, keep_blank_values=True)
                if any(query.get("tlang", [])):
                    continue
                declared = query.get("lang", [""])[0]
                # Manual tracks may be direct files without timedtext params.
                # ASR needs either a declared language or an original marker.
                if not declared:
                    if kind != "manual" and not label.endswith("-orig"):
                        continue
                    declared = label.removesuffix("-orig")
                base = declared.casefold().replace("_", "-").split("-")[0]
                if base != requested:
                    continue
                rank = (
                    0 if kind == "manual" else 1,
                    0 if label.endswith("-orig") else 1,
                    label,
                )
                candidates.append(
                    (rank, SourceCaptionTrack(label, kind, declared, url, ext))
                )
    if not candidates:
        raise ValueError(
            f"No untranslated {language} source captions available; "
            "use source-language ASR, not a translated caption track"
        )
    return min(candidates, key=lambda item: item[0])[1]
