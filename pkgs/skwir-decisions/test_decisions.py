import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from decisions import Queue


class ReviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "source"
        self.src.write_bytes(b"original")
        self.dst = self.root / "dest"
        self.file = self.root / "proposals.jsonl"
        self.row = {
            "id": "a",
            "revision": "1",
            "collection": "Group",
            "title": "Example",
            "source": str(self.src),
            "destination": str(self.dst),
            "action": "move",
            "sha256": hashlib.sha256(b"original").hexdigest(),
            "evidence": "test",
            "exceptions": "",
        }
        self.file.write_text(json.dumps(self.row))
        self.start()

    def start(self):
        self.q = Queue(self.root)
        self.r = self.q.rows[0]
        self.addCleanup(self.q.db.close)
        self.addCleanup(self.q.lock.close)

    def test_resume(self):
        self.q.decide(self.r, "Deferred")
        self.q.save(self.r, target=str(self.root / "new" / "edited"))
        self.q.lock.close()
        self.q.db.close()
        self.start()
        self.assertEqual(self.r["status"], "Deferred")
        self.q.decide(self.r, "Accept")
        self.assertFalse(self.src.exists())
        self.file.write_text("")
        self.q.reload()
        self.q.decide(self.q.rows[0], "Reopen")
        self.assertEqual(self.src.read_bytes(), b"original")

    def test_conflict(self):
        self.dst.write_bytes(b"occupied")
        with self.assertRaises(FileExistsError):
            self.q.decide(self.r, "Accept")
        self.assertEqual(self.dst.read_bytes(), b"occupied")
        self.assertEqual(self.src.read_bytes(), b"original")

    def test_stale(self):
        self.src.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.q.decide(self.r, "Accept")
        self.assertFalse(self.dst.exists())

    def test_recovery(self):
        self.q.decide(self.r, "Accept")
        self.q.save(self.r, status="Moving")
        self.q.reload()
        self.assertEqual(self.q.rows[0]["status"], "Moved")
        self.src.write_bytes(b"new")
        with self.assertRaises(FileExistsError):
            self.q.decide(self.q.rows[0], "Reopen")
        self.assertEqual(self.src.read_bytes(), b"new")

    def test_revision(self):
        self.q.decide(self.r, "Dismissed")
        self.file.write_text(
            json.dumps(
                self.row | {"revision": "2", "action": "review", "destination": ""}
            )
        )
        self.q.reload()
        r = self.q.rows[0]
        self.assertEqual(r["status"], "Pending")
        self.q.decide(r, "Accept")
        self.assertTrue(self.src.exists())
        self.assertFalse(self.dst.exists())

    def test_new_link(self):
        (self.root / "link").hardlink_to(self.src)
        with self.assertRaises(ValueError):
            self.q.decide(self.r, "Accept")
        self.assertTrue(self.src.exists())
        self.assertFalse(self.dst.exists())
