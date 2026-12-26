# @sinnix-package: skip
import os
import runpy
import tempfile
import unittest
from pathlib import Path

from PIL import Image

prep = runpy.run_path(str(Path(__file__).parents[1] / "skwir-prepare.py"))


class Preparation(unittest.TestCase):
    def test_issue_numbers_and_text(self):
        self.assertNotEqual(
            prep["stem"](Path("issue_10.pdf")), prep["stem"](Path("issue_11.pdf"))
        )
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "blank.png"
            Image.new("RGB", (128, 128), "white").save(image)
            self.assertEqual(prep["image_text"](image), "Little detected text")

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
