"""sinnix media: captions, sound, packaging and the offline film library."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import (
    audio,
    captions,
    hearing,
    ingest,
    library,
    media,
    pack,
    review,
    speech,
    workers,
)
from .errors import MediaError

LIBRARY = Path("/realm/library/video/biblioteka")


def passage(text: str) -> tuple[float, float]:
    try:
        start, end = (float(part) for part in text.split("-"))
    except ValueError:
        raise argparse.ArgumentTypeError(
            "write a passage as START-END in seconds"
        ) from None
    return start, end


def languages(text: str) -> list[str]:
    return text.split(",")


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="sinnix media", description=__doc__)
    sub = top.add_subparsers(dest="command", required=True)

    def add(name: str, summary: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, help=summary, description=summary)

    p = add("inspect", "Show a file's streams, languages, clocks and digest.")
    p.add_argument("media", type=Path)
    p = add(
        "ingest",
        "Keep a source file or web video with its streams and caption provenance.",
    )
    p.add_argument("source")
    p.add_argument("output", type=Path, help="new directory")
    p.add_argument("--language", default="en", help="language spoken in the source")
    p.add_argument("--max-height", type=int, default=1080)
    p.add_argument("--no-captions", action="store_true")
    p = add(
        "captions",
        "Make VTT, SRT and ASS from a script, and burn them in with --video.",
    )
    p.add_argument("script", type=Path)
    p.add_argument("output", type=Path, help="new directory")
    p.add_argument("--video", type=Path)
    p.add_argument("--fonts", type=Path)
    p.add_argument("--threads", type=int, default=4)
    p = add("speak", "Read lines in their speakers' cloned voices on the local GPU.")
    p.add_argument(
        "script",
        type=Path,
        help="JSON with voices (wav, text) and lines (id, start, end, voice, text)",
    )
    p.add_argument("output", type=Path, help="new directory")
    p.add_argument(
        "--reuse",
        type=Path,
        metavar="FOLDER",
        help="keep unchanged takes from an earlier result",
    )
    p.add_argument("--cpu", action="store_true", help="run without the GPU, slowly")
    p = add("models", "Check the local speech models, or fetch a declared one.")
    p.add_argument("name", nargs="?")
    p.add_argument("--fetch", action="store_true")
    p = add(
        "fit",
        "Place recorded takes on the source clock, or name those that do not fit.",
    )
    p.add_argument("takes", type=Path, help="JSON list of id, start, end and wav")
    p.add_argument("output", type=Path, help="new directory")
    p.add_argument(
        "--duration", type=float, required=True, help="length of the picture in seconds"
    )
    p.add_argument(
        "--max-speed",
        type=float,
        default=1.0,
        help="allow takes to be shortened up to this factor; reword or record again first",
    )
    p.add_argument("--max-shift", type=float, default=0.30)
    p.add_argument("--min-pause", type=float, default=0.11)
    p = add("changes", "List the passages that differ between two results of fit.")
    p.add_argument("before", type=Path)
    p.add_argument("after", type=Path)
    p = add("mix", "Mix a speech track with the original ambience.")
    p.add_argument("speech", type=Path)
    p.add_argument("output", type=Path, help="new directory")
    p.add_argument("--bed", type=Path, help="recording with the voices removed")
    p.add_argument("--original", type=Path, help="recording used for --keep passages")
    p.add_argument(
        "--keep",
        type=passage,
        action="append",
        metavar="START-END",
        help="play the original here; repeat for more passages",
    )
    p.add_argument("--codec", choices=sorted(audio.CODECS), default="aac")
    p = add(
        "pack", "Put the picture, the new sound and the original sound into one MP4."
    )
    p.add_argument("video", type=Path)
    p.add_argument("audio", type=Path)
    p.add_argument("output", type=Path, help="new directory")
    p.add_argument(
        "--language", required=True, help="language of the new sound, such as pol"
    )
    p.add_argument("--label", required=True, help="name of the new audio track")
    p.add_argument("--original", type=Path)
    p.add_argument("--original-language")
    p.add_argument("--title")
    p.add_argument(
        "--tv", action="store_true", help="encode the picture as 1080p H.264"
    )
    p = add(
        "review", "Cut a file into consecutive sound pieces, or extract one passage."
    )
    p.add_argument("media", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--passage", type=passage, metavar="START-END")
    p.add_argument(
        "--passages", type=Path, metavar="FILE", help="JSON list written by changes"
    )
    p.add_argument("--track", type=int, default=0)
    p.add_argument("--seconds", type=int, default=15)
    p.add_argument("--codec", choices=["wav", "opus"], default="wav")
    p = add(
        "probe",
        "Test whether audio reaches you: make tones, listen, then give --answer.",
    )
    p.add_argument("folder", type=Path)
    p.add_argument("--answer", metavar="LHLH...")
    p = add("heard", "Say whether a listening record covers this exact file.")
    p.add_argument("media", type=Path)
    p.add_argument("record", type=Path)
    p = add("verify", "Check a film against its promised digest, languages and length.")
    p.add_argument("media", type=Path)
    p.add_argument(
        "--languages", type=languages, help="audio languages in order, such as pol,eng"
    )
    p.add_argument("--duration", type=float)
    p.add_argument("--sha256")
    p.add_argument("--decode", action="store_true", help="decode the whole file")
    p = add("stale", "List inputs and outputs that changed since a result was made.")
    p.add_argument("results", type=Path, nargs="+")

    p = add("library", "Check, rebuild and publish the offline film library.")
    p.add_argument("--root", type=Path, default=LIBRARY)
    lib = p.add_subparsers(dest="action", required=True)
    q = lib.add_parser("list", help="list titles and editions")
    q.add_argument("words", nargs="*")
    q = lib.add_parser("check", help="check every file; --digests reads all of them")
    q.add_argument("--digests", action="store_true")
    q = lib.add_parser("build", help="write the viewer and playlists from the manifest")
    q.add_argument("--manifest", type=Path, help="an earlier manifest to return to")
    q = lib.add_parser("publish", help="add a reviewed film as an edition")
    q.add_argument("title_id")
    q.add_argument("film", type=Path)
    q.add_argument("--edition", required=True)
    q.add_argument("--kind", required=True, choices=sorted(library.PREFERENCE))
    q.add_argument("--label", required=True)
    q.add_argument("--languages", type=languages, required=True)
    q.add_argument(
        "--sha256", required=True, help="digest of the file that was reviewed"
    )
    q.add_argument("--captions", type=Path)
    q.add_argument(
        "--listening",
        type=Path,
        metavar="FILE",
        help="listening record; new sound without one is shown as unreviewed",
    )
    q.add_argument(
        "--details", type=Path, help="JSON with title, author, kind, poster and more"
    )
    q = lib.add_parser("export", help="copy one edition to a drive and read it back")
    q.add_argument("title_id")
    q.add_argument("edition")
    q.add_argument("target", type=Path)
    q.add_argument(
        "--full-size", action="store_true", help="copy a picture above 1080p as it is"
    )
    return top


def _library(args: argparse.Namespace) -> Any:
    root = args.root
    if args.action == "list":
        words = [w.casefold() for w in args.words]
        for title in library.load(root)["titles"]:
            if all(
                w
                in f"{title['id']} {title['author']} {title['title']} {title.get('original', '')}".casefold()
                for w in words
            ):
                print(f"{title['id']}  {title['author']} — {title['title']}")
                for e in title["editions"]:
                    print(
                        f"    {e['id']:12} {e['label']}, {e['resolution']}, {e['file']}"
                    )
        return None
    if args.action == "check":
        problems = library.check(root, digests=args.digests)
        if problems:
            raise MediaError("\n".join(problems))
        return {"library": str(root), "problems": 0, "digests_read": args.digests}
    if args.action == "build":
        return library.build(root, args.manifest)
    if args.action == "export":
        return library.export(
            root, args.title_id, args.edition, args.target, full_size=args.full_size
        )
    details = (
        json.loads(args.details.read_text(encoding="utf-8")) if args.details else None
    )
    return library.publish(
        root,
        args.title_id,
        args.film,
        edition_id=args.edition,
        kind=args.kind,
        label=args.label,
        languages=args.languages,
        digest=args.sha256,
        captions=args.captions,
        details=details,
        listening=args.listening,
    )


def run(args: argparse.Namespace) -> Any:
    match args.command:
        case "inspect":
            return media.describe(args.media)
        case "ingest":
            return ingest.ingest(
                args.source,
                args.output,
                language=args.language,
                max_height=args.max_height,
                captions=not args.no_captions,
            )
        case "captions":
            return captions.make_captions(
                args.script,
                args.output,
                video=args.video,
                fonts=args.fonts,
                threads=args.threads,
            )
        case "speak":
            return speech.speak(
                args.script, args.output, reuse=args.reuse, cpu=args.cpu
            )
        case "models":
            if args.fetch and args.name:
                return workers.fetch(args.name)
            return workers.status(args.name)
        case "fit":
            return audio.fit(
                args.takes,
                args.output,
                args.duration,
                max_speed=args.max_speed,
                max_shift=args.max_shift,
                min_pause=args.min_pause,
            )
        case "mix":
            return audio.mix(
                args.speech,
                args.output,
                bed=args.bed,
                original=args.original,
                keep=args.keep,
                codec=args.codec,
            )
        case "pack":
            return pack.pack(
                args.video,
                args.audio,
                args.output,
                language=args.language,
                label=args.label,
                original=args.original,
                original_language=args.original_language,
                title=args.title,
                television=args.tv,
            )
        case "changes":
            return audio.changes(args.before, args.after)
        case "review":
            if args.passages:
                rows = json.loads(args.passages.read_text(encoding="utf-8"))
                return {
                    "prepared": str(args.output),
                    "heard": False,
                    "passages": review.review_passages(args.media, rows, args.output),
                }
            if args.passage:
                start, end = args.passage
                review.review_clip(args.media, args.output, start, end - start)
                return {"prepared": str(args.output), "heard": False}
            samples = review.review_audio(
                args.media,
                args.output,
                track=args.track,
                seconds=args.seconds,
                codec=args.codec,
            )
            return {
                "prepared": str(args.output),
                "seconds": samples / 24000,
                "heard": False,
            }
        case "probe":
            return (
                hearing.answer_probe(args.folder, args.answer)
                if args.answer
                else hearing.make_probe(args.folder)
            )
        case "heard":
            state = hearing.listening_state(args.media, args.record)
            if state["status"] != "heard":
                raise MediaError(
                    "Unreviewed sound:\n"
                    + "\n".join(f"  {m}" for m in state["missing"])
                )
            return state
        case "verify":
            return pack.verify(
                args.media,
                languages=args.languages,
                duration=args.duration,
                digest=args.sha256,
                decode=args.decode,
            )
        case "stale":
            found = {str(p): media.stale(p) for p in args.results}
            if any(found.values()):
                raise MediaError(
                    "\n".join(f"{p}: {x}" for p, xs in found.items() for x in xs)
                )
            return {"current": list(found)}
        case _:
            return _library(args)


def main() -> int:
    args = parser().parse_args()
    try:
        result = run(args)
    except (MediaError, FileNotFoundError) as exc:
        print(f"sinnix media: {exc}", file=sys.stderr)
        return 1
    if result is not None:
        json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
