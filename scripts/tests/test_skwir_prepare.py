# @sinnix-package: skip
import json
import os
import runpy
import tempfile
import unittest
from pathlib import Path

from PIL import Image

prep = runpy.run_path(str(Path(__file__).parents[1] / "skwir-prepare.py"))


class Preparation(unittest.TestCase):
    def test_marker_context(self):
        marker = prep["marker_context"]
        self.assertEqual(marker(b"<p>paywall</p>")[0], "Paywall mention")
        self.assertEqual(marker(b"<script>paywall</script>")[0], "Active markup")
        page = b'<div data-component-name="PaywallToDOM"></div>'
        self.assertEqual(marker(page)[0], "Little after break")
        self.assertEqual(
            marker(page + b"<p>" + b"word " * 250 + b"</p>")[0], "Text after break"
        )
        self.assertEqual(marker(page + b"subscribe to read")[0], "Subscription wording")

    def test_index_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "article"
            src.write_bytes(b"abc")
            copy = Path(tmp) / "old"
            copy.write_bytes(b"abc")
            name = str(src)
            digest = prep["hashlib"].sha256(b"abc").hexdigest()
            row = {
                "source": name,
                "revision": "a",
                "sha256": digest,
                "exceptions": "",
                "evidence": "",
                "destination": "",
            }
            cache = {
                name: {"signature": prep["signature"](src), "facts": {"sha256": digest}}
            }
            paths = {
                name: {
                    "indexed": False,
                    "sha256": None,
                    "topic": ("news", tmp, "known"),
                    "preservation": ("empty at survey time", tmp, "known"),
                }
            }
            context = prep["context_rows"]
            item = context([row], paths, cache, {})[name]
            self.assertEqual(item["basis"], "Folder rules only")
            self.assertIn("empty folder", item["reason"])
            paths[str(copy)] = {
                "indexed": True,
                "sha256": digest,
                "topic": ("history", tmp, "known"),
            }
            item = context([row], paths, cache, {})[name]
            self.assertEqual(item["reason"], "Different topics")
            self.assertEqual(item["peers"], [str(copy)])
            src.unlink()
            self.assertEqual(
                context([row], paths, cache, {})[name]["reason"], "Recheck source"
            )

    def test_article_defaults(self):
        parse = prep["article_facts"]
        page = b"<h1>One &amp; two</h1><p>" + b"word " * 250 + b"</p>"
        self.assertEqual(parse(page)["name"], "One & two")
        self.assertNotIn("hold", parse(page))
        self.assertIn("hold", parse(page + b'<div class="paywall"></div>'))
        self.assertIn("hold", parse(b"<h1>Short</h1><p>excerpt</p>"))
        self.assertIn("problem", parse(b"403 forbidden"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = root / "catalog.json"
            catalog.write_text('{"assets":[]}')
            (root / "nested").mkdir()
            for folder in [root, root / "nested"]:
                p = folder / "story.html"
                p.write_bytes(page)
                os.utime(p, (1, 1))
            rule = {"label": "Stories", "match": ".*[.]html", "article": True}
            plan = {
                "roots": {tmp: [rule]},
                "top_level_only": True,
                "exclude_dirs": [],
                "catalog": str(catalog),
            }
            files, counts, _ = prep["scan"](plan, {}, None)
            (row,) = prep["proposals"](files, counts)
            self.assertEqual(row["action"], "review")
            self.assertTrue(
                row["evidence"].startswith("Keep local article in place · ")
            )
            self.assertEqual(row["exceptions"], "")
            rule["caution"] = "Inspect the edition."
            (held,) = prep["proposals"](files, counts)
            self.assertEqual(held["exceptions"], rule["caution"])
            self.assertNotEqual(held["revision"], row["revision"])
            rule["destination"] = tmp
            with self.assertRaises(ValueError):
                prep["scan"](plan, {}, None)

    def test_issue_numbers_and_text(self):
        self.assertNotEqual(
            prep["stem"](Path("issue_10.pdf")), prep["stem"](Path("issue_11.pdf"))
        )
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "blank.png"
            Image.new("RGB", (128, 128), "white").save(image)
            self.assertEqual(prep["image_text"](image), "Little detected text")

    def test_publication_preserves_prior_bytes_and_rejects_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            feed = Path(tmp) / "feed"
            prior = b'{"id":"1","source":"a","revision":"saved"}\n'
            feed.write_bytes(prior)
            row = {"id": "2", "source": "b"}
            publish = prep["publish"]
            publish(feed, [row], prior)
            combined = feed.read_bytes()
            self.assertTrue(combined.startswith(prior))
            publish(feed, [row], combined)
            for conflict in (dict(row, id="1", source="c"), dict(row, revision="edit")):
                with self.assertRaises(ValueError):
                    publish(feed, [conflict], combined)
            feed.write_bytes(prior)
            with self.assertRaises(ValueError):
                publish(feed, [row], combined)
            self.assertEqual(feed.read_bytes(), prior)

    def test_reader_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "test.azw3"
            p.write_bytes(b"truncated")
            self.assertIn("problem", prep["reader_facts"](p))
            data = bytearray(200)
            data[60:68] = b"BOOKMOBI"
            data[81] = 94
            data[89] = 200
            data[110:114] = b"MOBI"
            data[181] = 92
            data[185] = 4
            data[186:190] = b"Test"
            p.write_bytes(data)
            self.assertEqual(prep["reader_facts"](p)["name"], "Test")

    def test_companions_and_revision_privacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            catalog = base / "catalog"
            catalog.write_text('{"assets":[]}')
            src = base / "src"
            src.mkdir()
            for name in ["draft.md", "print.html"]:
                p = src / name
                p.write_text("sample words for private comparison")
                os.utime(p, (1, 1))
            rule = {
                "bundle": "manual",
                "members": 2,
                "label": "Keep",
                "revisions": "manual",
            }
            config = {
                "roots": {
                    str(src): [
                        dict(rule, match="draft.md"),
                        dict(rule, match="print.html", reference_only=True),
                    ]
                },
                "catalog": str(catalog),
                "exclude_dirs": [],
            }
            files, counts, _ = prep["scan"](config, {}, None)
            (row,) = prep["proposals"](files, counts)
            self.assertIn("100.0%", row["evidence"])
            self.assertNotIn("sample words", str(row))
            self.assertEqual(row["related"], [str(p)])
            with p.open():
                files, counts, _ = prep["scan"](config, {}, None)
                self.assertEqual(counts[str(src)]["open"], 1)
                with self.assertRaises(ValueError):
                    prep["proposals"](files, counts)

    def test_catalog_scope_and_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = root / "report.md"
            p.write_text("dated report")
            os.utime(p, (1, 1))
            (root / "hydrus-manifest.json").write_text("not part of this selection")
            alias = root / "old"
            alias.symlink_to(p)
            asset = {
                "id": "report",
                "title": "Historical report",
                "description": "The scope differs from the current edition.",
                "uncertainties": ["Check publication date."],
                "location_status": "available",
                "current_path": str(p),
                "identity": {"inode": p.stat().st_ino, "size": 12, "mtime_ns": 10**9},
            }
            catalog = root / "catalog.json"
            rule = {"match": ".*", "label": "Dated reports"}
            config = {
                "catalog": str(catalog),
                "roots": {tmp: [rule]},
                "catalog_ids": {tmp: ["report"]},
                "exclude_dirs": [],
            }

            def prepare():
                catalog.write_text(json.dumps({"assets": [asset]}))
                files, counts, _ = prep["scan"](config, {}, None)
                self.assertEqual(counts[tmp]["files"], 1)
                (row,) = prep["proposals"](files, counts)
                return row

            row = prepare()
            self.assertEqual(row["collection"], "Dated reports")
            self.assertIn("Historical report", row["evidence"])
            self.assertIn("Check publication date", row["evidence"])
            self.assertEqual(row["action"], "review")
            asset["identity"]["sha256"] = "0" * 64
            changed = prepare()
            self.assertIn("hash differs", changed["evidence"])
            self.assertNotIn("Historical report", changed["evidence"])
            self.assertNotEqual(row["revision"], changed["revision"])
            asset["current_path"] = str(alias)
            with self.assertRaises(ValueError):
                prepare()
            asset["current_path"] = str(p)
            rule["destination"] = tmp
            with self.assertRaises(ValueError):
                prepare()
            del rule["destination"]
            config["catalog_ids"] = {}
            with self.assertRaises(ValueError):
                prepare()

    def test_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "in"
            target = root / "out"
            source.mkdir()
            target.mkdir()
            catalog = root / "catalog.json"
            catalog.write_text('{"assets":[]}')
            config = {
                "roots": {
                    str(source): [
                        {"match": ".*", "label": "File", "destination": str(target)}
                    ]
                },
                "catalog": str(catalog),
                "exclude_dirs": [],
            }

            def run():
                files, counts, errors = prep["scan"](config, {}, None)
                self.assertFalse(errors)
                return {
                    Path(r["source"]).name: r for r in prep["proposals"](files, counts)
                }

            def write(name, data):
                p = source / name
                p.write_bytes(data)
                os.utime(p, (1, 1))

            image = root / "example.png"
            Image.new("RGB", (16, 16), "red").save(image)
            write("first.png", image.read_bytes())
            first = run()["first.png"]
            self.assertEqual(first["action"], "move")
            self.assertEqual(run()["first.png"], first)
            (target / "first.png").symlink_to(root / "missing")
            self.assertEqual(run()["first.png"]["action"], "review")
            write("second.png", image.read_bytes())
            write("failed.pdf", b"429: retry later")
            (source / "alias.png").symlink_to(image)
            os.link(image, source / "hard.png")
            rows = run()
            self.assertEqual(set(rows), {"failed.pdf", "first.png", "second.png"})
            self.assertIn("HTTP 429", rows["failed.pdf"]["evidence"])
            self.assertIn("sha256:", rows["second.png"]["evidence"])
            self.assertEqual(rows["first.png"]["id"], first["id"])
            self.assertNotEqual(rows["first.png"]["revision"], first["revision"])
            self.assertTrue(all(not row["destination"] for row in rows.values()))
            self.assertEqual((source / "first.png").read_bytes(), image.read_bytes())
            self.assertEqual((source / "first.png").stat().st_mtime, 1)


if __name__ == "__main__":
    unittest.main()
