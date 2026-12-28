import json
import re

import pytest
from sinnix_media import library
from sinnix_media.errors import MediaError
from sinnix_media.media import run_ffmpeg, sha256


def film(path, frequency, seconds=2):
    run_ffmpeg(
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=s=320x180:r=10:d={seconds}",
        "-f",
        "lavfi",
        "-i",
        f"sine={frequency}:d={seconds}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-metadata:s:a:0",
        "language=pol",
        path,
    )
    return path


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "biblioteka"
    (root / "techniczne").mkdir(parents=True)
    (root / "plakaty").mkdir()
    (root / "plakaty/film-1.jpg").write_bytes(b"poster")
    (root / library.MANIFEST).write_text(
        json.dumps({"version": 1, "titles": [], "playlists": {}})
    )
    source = film(tmp_path / "one.mp4", 300)
    library.publish(
        root,
        "film-1",
        source,
        edition_id="napisy",
        kind="original",
        label="Oryginał",
        languages=["pol"],
        digest=sha256(source),
        details={
            "title": "Pytanie? </script>",
            "author": "Autor",
            "kind": "film",
            "poster": "plakaty/film-1.jpg",
        },
    )
    return root


def add_dub(root, source, **changes):
    options = {
        "edition_id": "dub",
        "kind": "dub",
        "label": "Dubbing PL",
        "languages": ["pol"],
        "digest": sha256(source),
        **changes,
    }
    return library.publish(root, "film-1", source, **options)


def rows(root):
    page = (root / "index.html").read_text()
    data = re.search(r'id="catalog-data">(.*?)</script>', page, re.S)[1]
    return json.loads(data)


def test_viewer_and_playlist_come_from_one_manifest(root, tmp_path):
    add_dub(root, film(tmp_path / "two.mp4", 500))
    (row,) = rows(root)
    assert row["title"] == "Pytanie? </script>" and row["polish"] == "dub"
    assert [v["key"] for v in row["versions"]] == ["napisy", "dub"]
    playlist = root / "playlisty/Wszystkie.m3u8"
    entry = playlist.read_text().splitlines()[-1]
    assert (playlist.parent / entry).resolve() == (
        root / library.load(root)["titles"][0]["editions"][1]["file"]
    )
    assert library.check(root, digests=True) == []


def test_the_library_plays_after_moving_and_losing_its_sources(root, tmp_path):
    (tmp_path / "one.mp4").unlink()
    moved = tmp_path / "elsewhere"
    root.rename(moved)
    assert library.check(moved, digests=True) == []
    assert str(tmp_path) not in (moved / "index.html").read_text()


def test_a_correction_keeps_the_position_key_and_can_be_undone(root, tmp_path):
    first = add_dub(root, film(tmp_path / "two.mp4", 500))
    before = (root / "index.html").read_text()
    second = add_dub(root, film(tmp_path / "three.mp4", 700))
    assert second["replaced"] == first["edition"]["file"] != second["edition"]["file"]
    assert second["edition"]["key"] == first["edition"]["key"]
    earlier = max(
        (root / library.PREVIOUS).iterdir(), key=lambda p: p.stat().st_mtime_ns
    )
    library.build(root, earlier)
    assert (root / "index.html").read_text() == before
    assert library.check(root, digests=True) == []


def test_only_the_reviewed_bytes_are_published(root, tmp_path):
    page = (root / "index.html").read_text()
    source = film(tmp_path / "two.mp4", 500)
    with pytest.raises(MediaError, match="digest"):
        add_dub(root, source, digest="0" * 64)
    with pytest.raises(MediaError, match="audio languages"):
        add_dub(root, source, languages=["eng"])
    assert (root / "index.html").read_text() == page


def test_a_stopped_publication_leaves_the_old_library(root, tmp_path, monkeypatch):
    page = (root / "index.html").read_text()
    source = film(tmp_path / "two.mp4", 500)

    def stopped(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(library, "_commit", stopped)
        with pytest.raises(KeyboardInterrupt):
            add_dub(root, source)
    assert (root / "index.html").read_text() == page and library.check(root) == []
    add_dub(root, source)
    assert len(rows(root)[0]["versions"]) == 2


def test_links_and_outside_paths_are_reported(root, tmp_path):
    manifest = library.load(root)
    poster = root / "plakaty/film-1.jpg"
    poster.unlink()
    (tmp_path / "outside.jpg").write_bytes(b"x")
    poster.symlink_to(tmp_path / "outside.jpg")
    assert library.check(root) == ["not a file of its own: plakaty/film-1.jpg"]
    for name in ("/etc/passwd", "../one.mp4", "a\\b", "https://example.org/x", ""):
        manifest["titles"][0]["poster"] = name
        assert "Not a library path" in library.check(root, manifest)[0]


def test_export_reads_back_and_never_replaces_another_file(root, tmp_path):
    drive = tmp_path / "drive"
    drive.mkdir()
    (drive / "holiday.mp4").write_bytes(b"theirs")
    first = library.export(root, "film-1", "napisy", drive)
    assert "?" not in first["file"] and first["copied"]
    assert library.export(root, "film-1", "napisy", drive)["copied"] is False
    with open(first["file"], "ab") as out:
        out.write(b"!")
    with pytest.raises(MediaError, match="different file"):
        library.export(root, "film-1", "napisy", drive)
    assert (drive / "holiday.mp4").read_bytes() == b"theirs"
    with pytest.raises(MediaError, match="mounted"):
        library.export(root, "film-1", "napisy", tmp_path / "absent")


@pytest.mark.parametrize(
    "label, fits",
    [
        ("1080p", True),
        ("720p", True),
        ("1920×1080", True),
        ("4K", False),
        ("2160p (4:3)", False),
        ("2560×1440", False),
        ("unknown", False),
    ],
)
def test_export_reads_every_resolution_label_in_use(root, tmp_path, label, fits):
    manifest = library.load(root)
    manifest["titles"][0]["editions"][0]["resolution"] = label
    (root / library.MANIFEST).write_text(json.dumps(manifest))
    if not fits:
        with pytest.raises(MediaError, match="Drive copies are 1080p"):
            library.export(root, "film-1", "napisy", tmp_path)
    assert library.export(root, "film-1", "napisy", tmp_path, full_size=not fits)[
        "copied"
    ]
