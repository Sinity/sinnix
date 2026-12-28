"""The offline film library: one manifest, and everything generated from it.

`techniczne/katalog.json` lists titles, their editions and the exact file of
each. The viewer and the playlists are written from it. Media files never
change after publication: a new rendition gets a new name, so restoring an
earlier manifest restores an earlier library.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlsplit

from .errors import MediaError
from .hearing import listening_state
from .media import sha256
from .pack import verify

MANIFEST = "techniczne/katalog.json"
PREVIOUS = "techniczne/poprzednie"
IDENTITY = re.compile(r"[-_A-Za-z0-9]{1,120}")
SOURCES = {"youtube.com", "www.youtube.com", "youtu.be", "x.com", "www.x.com"}
# What the player starts with when a title has several performances.
PREFERENCE = {"dub": 0, "song": 1, "original": 2}


def inside(root: Path, name: Any) -> Path:
    """Resolve a manifest path, refusing anything that leaves the library."""
    if (
        not isinstance(name, str)
        or not name
        or name != name.strip()
        or "\\" in name
        or "\0" in name
        or ":" in name
    ):
        raise MediaError(f"Not a library path: {name!r}")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        raise MediaError(f"Not a library path: {name!r}")
    return root / path


def load(root: Path) -> dict[str, Any]:
    try:
        manifest = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise MediaError(f"{root} has no {MANIFEST}.") from None
    if manifest.get("version") != 1:
        raise MediaError(f"Unknown manifest version {manifest.get('version')!r}.")
    return manifest


def _assets(title: dict[str, Any]) -> Iterator[str]:
    yield title["poster"]
    yield from title.get("subtitles", {}).values()
    yield from title.get("files", {}).values()
    if title.get("report"):
        yield title["report"]
    for edition in title["editions"]:
        yield edition["file"]
        if edition.get("captions"):
            yield edition["captions"]


def check(
    root: Path, manifest: dict[str, Any] | None = None, *, digests: bool = False
) -> list[str]:
    """Every reason this library would not play from a copy of its own directory."""
    manifest = manifest or load(root)
    problems: list[str] = []
    titles: dict[str, set[str]] = {}
    files: set[str] = set()
    real_root = root.resolve()

    def exists(name: str) -> Path | None:
        try:
            path = inside(root, name)
        except MediaError as exc:
            problems.append(str(exc))
            return None
        if not path.is_file():
            problems.append(f"missing: {name}")
        elif path.is_symlink() or not path.resolve().is_relative_to(real_root):
            problems.append(f"not a file of its own: {name}")
        else:
            return path
        return None

    for title in manifest["titles"]:
        name = title["id"]
        if not IDENTITY.fullmatch(name) or name in titles:
            problems.append(f"invalid or repeated title id: {name!r}")
        titles[name] = {e["id"] for e in title["editions"]}
        if title["kind"] not in {"film", "teledysk"}:
            problems.append(f"{name}: unknown kind {title['kind']!r}")
        source = title.get("source")
        if source and (
            urlsplit(source).scheme != "https"
            or urlsplit(source).hostname not in SOURCES
        ):
            problems.append(f"{name}: source link is not an accepted address")
        if not title["editions"]:
            problems.append(f"{name}: no editions")
        if any(
            len({e[k] for e in title["editions"]}) != len(title["editions"])
            for k in ("id", "key")
        ):
            problems.append(f"{name}: repeated edition id or key")
        for asset in _assets(title):
            exists(asset)
        for edition in title["editions"]:
            if edition["file"] in files:
                problems.append(f"{name}: {edition['file']} belongs to two editions")
            files.add(edition["file"])
            if edition["kind"] not in PREFERENCE or not 0 < edition["duration"] < 86400:
                problems.append(f"{name}/{edition['id']}: invalid kind or duration")
            path = inside(root, edition["file"])
            if path.is_file() and path.stat().st_size != edition["bytes"]:
                problems.append(f"{name}/{edition['id']}: size changed")
            elif digests and path.is_file() and sha256(path) != edition["sha256"]:
                problems.append(f"{name}/{edition['id']}: contents changed")
    for group in manifest.get("shelves", {}).values():
        for asset in group.values():
            exists(asset)
    for playlist, items in manifest.get("playlists", {}).items():
        inside(root, playlist)
        for title, edition in items:
            if edition not in titles.get(title, ()):
                problems.append(f"playlist {playlist}: unknown {title}/{edition}")
    return problems


def _clock(seconds: float) -> str:
    minutes, rest = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{rest:02d}" if hours else f"{minutes}:{rest:02d}"


def _rate(text: str) -> str:
    top, _, bottom = (text or "").partition("/")
    try:
        return (
            f"{float(top) / float(bottom or 1):.2f}".rstrip("0").rstrip(".") + " kl./s"
        )
    except (ValueError, ZeroDivisionError):
        return ""


def default_edition(title: dict[str, Any]) -> dict[str, Any]:
    return min(title["editions"], key=lambda e: PREFERENCE[e["kind"]])


def _unheard(edition: dict[str, Any]) -> str:
    return (
        " · nieodsłuchane"
        if edition.get("listening", {}).get("status") == "unreviewed"
        else ""
    )


def viewer_rows(root: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for title in manifest["titles"]:
        first = title["editions"][0]
        versions = [
            {
                "key": e["key"],
                "kind": e["kind"],
                "src": quote(e["file"]),
                "duration": e["duration"],
                "label": e["label"] + _unheard(e),
                "resolution": e["resolution"],
                "size": f"{e['bytes'] / 1e9:.2f} GB",
                "captions": (
                    inside(root, e["captions"]).read_text(encoding="utf-8-sig")
                    if e.get("captions")
                    else None
                ),
            }
            for e in title["editions"]
        ]
        rows.append(
            {
                "id": title["id"],
                "title": title["title"],
                "author": title["author"],
                "original": title.get("original", ""),
                "kind": title["kind"],
                "duration": first["duration"],
                "durationText": _clock(first["duration"]),
                "resolution": first["resolution"],
                "fps": _rate(first.get("frame_rate", "")),
                "size": versions[0]["size"],
                "src": versions[0]["src"],
                "poster": quote(title["poster"]),
                "subtitles": {
                    k: quote(v) for k, v in title.get("subtitles", {}).items()
                },
                "report": quote(title["report"]) if title.get("report") else None,
                "note": title.get("note", ""),
                "updated": title.get("updated", 0),
                "revised": bool(title.get("revised")),
                "source": title.get("source"),
                "archive": bool(title.get("archive")),
                "versions": versions,
                "files": {k: quote(v) for k, v in title.get("files", {}).items()},
                "polish": next(
                    (e["kind"] for e in title["editions"] if e["kind"] != "original"),
                    None,
                ),
            }
        )
    return rows


def render_viewer(rows: list[dict[str, Any]]) -> str:
    parts = {"ROOT": "./", "ART": {}, "DATA": rows}
    template = Path(__file__).with_name("view.html").read_text(encoding="utf-8")
    return re.sub(
        r"%%(DATA|ROOT|ART)%%",
        lambda m: json.dumps(
            parts[m[1]], ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).replace("<", r"\u003c"),
        template,
    )


def playlist_text(manifest: dict[str, Any], items: list[list[str]]) -> str:
    titles = {t["id"]: t for t in manifest["titles"]}
    rows = ["#EXTM3U"]
    for title_id, edition_id in items:
        title = titles[title_id]
        edition = next(e for e in title["editions"] if e["id"] == edition_id)
        label = f"{title['author']} — {title['title']}".replace("\n", " ")
        rows += [f"#EXTINF:{round(edition['duration'])},{label}", edition["file"]]
    return "\n".join(rows) + "\n"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as out:
        out.write(text)
        out.flush()
        os.fsync(out.fileno())
    os.chmod(out.name, 0o644)
    os.replace(out.name, path)


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    with (root / "techniczne/.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _commit(root: Path, manifest: dict[str, Any]) -> None:
    """Write everything a manifest produces. The viewer changes last."""
    problems = check(root, manifest)
    if problems:
        raise MediaError(
            "The library would be incomplete:\n  " + "\n  ".join(problems[:20])
        )
    page = render_viewer(viewer_rows(root, manifest))
    everything = [[t["id"], default_edition(t)["id"]] for t in manifest["titles"]]
    playlists = {**manifest.get("playlists", {}), "Wszystkie": everything}
    texts = {
        inside(root, f"playlisty/{name}.m3u8"): playlist_text(manifest, items).replace(
            "\nmedia/", "\n../media/"
        )
        for name, items in playlists.items()
    }
    current = root / MANIFEST
    text = json.dumps(manifest, ensure_ascii=False, indent=1) + "\n"
    if current.is_file() and current.read_text(encoding="utf-8") != text:
        keep = (
            root
            / PREVIOUS
            / f"{time.strftime('%Y%m%dT%H%M%S')}-{sha256(current)[:12]}.json"
        )
        keep.parent.mkdir(exist_ok=True)
        shutil.copyfile(current, keep)
    for path, body in texts.items():
        _write(path, body)
    _write(current, text)
    _write(root / "index.html", page)


def build(root: Path, manifest_file: Path | None = None) -> dict[str, Any]:
    """Regenerate the viewer and playlists, optionally from an earlier manifest."""
    with _locked(root):
        manifest = (
            load(root)
            if manifest_file is None
            else json.loads(manifest_file.read_text(encoding="utf-8"))
        )
        _commit(root, manifest)
    return {
        "titles": len(manifest["titles"]),
        "editions": sum(len(t["editions"]) for t in manifest["titles"]),
    }


def clone(source: Path, target: Path) -> str:
    """Copy a file, sharing blocks where the filesystem can, and read it back."""
    if os.path.lexists(target):
        raise MediaError(f"{target} already exists.")
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = sha256(source)
    partial = target.with_name(f".{target.name}.partial")
    try:
        with source.open("rb") as src, partial.open("xb") as dst:
            try:
                fcntl.ioctl(dst, 0x40049409, src.fileno())  # FICLONE
            except OSError:
                shutil.copyfileobj(src, dst, 8 << 20)
            dst.flush()
            os.fsync(dst.fileno())
            os.posix_fadvise(dst.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        if sha256(partial) != digest:
            raise MediaError(f"The copy of {source} differs from it.")
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    return digest


def publish(
    root: Path,
    title_id: str,
    film: Path,
    *,
    edition_id: str,
    kind: str,
    label: str,
    languages: list[str],
    digest: str,
    captions: Path | None = None,
    details: dict[str, Any] | None = None,
    listening: Path | None = None,
) -> dict[str, Any]:
    """Add a reviewed file as an edition, or as the new rendition of one."""
    if (
        kind not in PREFERENCE
        or not IDENTITY.fullmatch(edition_id)
        or not IDENTITY.fullmatch(title_id)
    ):
        raise MediaError("Invalid title id, edition id or kind.")
    facts = verify(film, languages=languages, digest=digest)
    picture = next(s for s in facts["streams"] if s["type"] == "video")
    with _locked(root):
        manifest = load(root)
        title = next((t for t in manifest["titles"] if t["id"] == title_id), None)
        if title is None:
            needed = {"title", "author", "kind", "poster"}
            if not details or not needed <= set(details):
                raise MediaError(
                    f"{title_id} is new. Give its {', '.join(sorted(needed))}."
                )
            title = {"id": title_id, **details, "editions": []}
            manifest["titles"].insert(0, title)
        elif details:
            title.update(details)
        folder = f"media/{title_id}/{edition_id}"
        name = f"{folder}/{picture['height']}p-{digest[:12]}.mp4"
        if not inside(root, name).is_file():
            clone(film, inside(root, name))
        row = {
            "id": edition_id,
            "key": edition_id,
            "kind": kind,
            "label": label,
            "file": name,
            "sha256": digest,
            "bytes": facts["bytes"],
            "duration": facts["duration"],
            "resolution": "4K"
            if picture["height"] >= 2160
            else f"{picture['height']}p",
            "frame_rate": picture["frame_rate"],
            "languages": languages,
        }
        if kind != "original":
            row["listening"] = listening_state(film, listening)
        if captions:
            row["captions"] = f"{folder}/{sha256(captions)[:12]}.vtt"
            if not inside(root, row["captions"]).is_file():
                clone(captions, inside(root, row["captions"]))
        old = next((e for e in title["editions"] if e["id"] == edition_id), None)
        if old:
            # The key names saved positions. It survives a new encode of the
            # same performance, not a new performance with another clock.
            if abs(old["duration"] - row["duration"]) <= 0.5:
                row["key"] = old["key"]
            title["editions"][title["editions"].index(old)] = row
        else:
            title["editions"].append(row)
        title["updated"] = time.time()
        _commit(root, manifest)
    return {"title": title_id, "edition": row, "replaced": old["file"] if old else None}


def _fits_1080p(label: str) -> bool:
    """Labels are written for people: 1080p, 1920×1080, 2160p (4:3), 4K. An unclear one does not fit."""
    height = re.search(r"×(\d+)|(\d+)p", label)
    return height is not None and int(height[1] or height[2]) <= 1080


def export(
    root: Path, title_id: str, edition_id: str, target: Path, *, full_size: bool = False
) -> dict[str, Any]:
    """Copy one edition out, for example to a drive, and read the copy back."""
    title = next((t for t in load(root)["titles"] if t["id"] == title_id), None)
    edition = next(
        (e for e in (title or {"editions": []})["editions"] if e["id"] == edition_id),
        None,
    )
    if edition is None:
        raise MediaError(f"The library has no {title_id}/{edition_id}.")
    if not full_size and not _fits_1080p(edition["resolution"]):
        raise MediaError(
            f"{title_id}/{edition_id} is {edition['resolution']}. Drive copies are 1080p. "
            "Publish a rendition made with pack --tv, or ask for --full-size."
        )
    if not target.is_dir():
        raise MediaError(f"{target} is not a directory. Is the drive mounted?")
    if shutil.disk_usage(target).free < edition["bytes"] + (64 << 20):
        raise MediaError(f"{target} has too little free space.")
    # exFAT and NTFS refuse these characters.
    name = re.sub(
        r'[<>:"/\\|?*\x00-\x1f]',
        "",
        f"{title['author']} – {title['title']} [{edition['label']}]",
    )
    final = target / f"{name.strip(' .')}.mp4"
    if any(p.name.casefold() == final.name.casefold() for p in target.iterdir()):
        if final.is_file() and sha256(final) == edition["sha256"]:
            return {"file": str(final), "sha256": edition["sha256"], "copied": False}
        raise MediaError(
            f"{final} exists and is a different file. Nothing was changed."
        )
    if clone(inside(root, edition["file"]), final) != edition["sha256"]:
        final.unlink()
        raise MediaError("The library's own file no longer matches its manifest.")
    return {"file": str(final), "sha256": edition["sha256"], "copied": True}
