import errno
import hashlib
import json
import os
import signal
import tempfile
import unittest
from pathlib import Path

import decisions
from decisions import Queue, identity, keep_default, matches_scope, rename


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

    def test_keep_exceptions_and_companion_scope(self):
        row = dict(
            self.r,
            revision="a" * 64,
            action="review",
            destination="",
            target="",
            evidence="Keep local article in place · HTML heading",
        )
        self.assertTrue(keep_default(row))
        for change in (
            {"context": {"reason": "History match"}},
            {"status": "Excluded"},
            {"status": "Reviewed"},
            {"target": "/edited"},
            {"action": "move"},
            {"exceptions": "Check"},
            {"related": ["/comparison"]},
            {"evidence": "No recommendation"},
        ):
            self.assertFalse(keep_default(row | change))
        row["related"] = ["/other/sub/reference"]
        for folder, expected in [("/other", True), ("/oth", False)]:
            self.assertEqual(
                matches_scope(row, row["source"], {folder}, {Path(folder)}), expected
            )

    def test_context_is_transient_and_hash_matches_are_checked(self):
        peer = self.root / "peer"
        peer.write_bytes(self.src.read_bytes())
        entry = {
            "revision": "1",
            "sha256": self.row["sha256"],
            "peers": [str(peer)],
            "reason": "Different topics",
            "basis": "Full hash",
            "detail": "History",
        }
        report = self.root / "context.json"
        report.write_text(
            json.dumps({"generation": "test", "entries": {str(self.src): entry}})
        )
        self.q.reload()
        (row,) = self.q.rows
        self.assertEqual(row["context"]["reason"], "Different topics")
        self.q.decide(row, "Deferred")
        self.assertNotIn(
            "context", self.q.db.execute("SELECT row FROM decisions").fetchone()[0]
        )
        self.q.reload()
        (row,) = self.q.rows
        stamp = self.q.preview(row, "Accept")
        peer.write_bytes(b"edited")
        with self.assertRaises(ValueError):
            self.q.decide(row, "Accept", stamp)
        self.assertTrue(self.src.exists())
        entry["revision"] = "2"
        report.write_text(
            json.dumps({"generation": "test", "entries": {str(self.src): entry}})
        )
        with self.assertRaisesRegex(ValueError, "feed changed"):
            self.q.preview(row, "Accept")
        self.q.reload()
        self.assertNotIn("context", self.q.rows[0])
        self.assertEqual(self.q.rows[0]["status"], "Deferred")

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

    def test_destination_linking_to_the_source_is_refused(self):
        self.dst.symlink_to(self.src)
        with self.assertRaises(FileExistsError):
            self.q.decide(self.r, "Accept")
        with self.assertRaises(FileExistsError):
            rename(self.src, self.dst, identity(self.src.lstat()))
        self.assertTrue(self.dst.is_symlink())
        self.assertEqual(self.src.read_bytes(), b"original")

    def test_source_swapped_for_a_symlink(self):
        real = self.root / "elsewhere"
        self.src.rename(real)
        self.src.symlink_to(real)
        with self.assertRaisesRegex(ValueError, "Not a regular file"):
            self.q.decide(self.r, "Accept")
        self.assertEqual(real.read_bytes(), b"original")
        self.assertFalse(self.dst.exists())

    def test_other_filesystem_is_refused_not_copied(self):
        shm = Path("/dev/shm")
        if not shm.is_dir() or shm.stat().st_dev == self.root.stat().st_dev:
            self.skipTest("needs a second filesystem")
        away = tempfile.TemporaryDirectory(dir=shm)
        self.addCleanup(away.cleanup)
        target = Path(away.name) / "dest"
        self.file.write_text(
            json.dumps(self.row | {"revision": "2", "destination": str(target)})
        )
        self.q.reload()
        with self.assertRaisesRegex(ValueError, "source filesystem"):
            self.q.decide(self.q.rows[0], "Accept")
        # The move itself also refuses, should a mount change after the preview.
        with self.assertRaises(OSError) as refused:
            rename(self.src, target, identity(self.src.lstat()))
        self.assertEqual(refused.exception.errno, errno.EXDEV)
        self.assertEqual(self.src.read_bytes(), b"original")
        self.assertFalse(target.exists())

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

    def accept_and_die(self, *, moved):
        """Accept in another process that is killed around the rename."""
        self.q.lock.close()
        self.q.db.close()
        child = os.fork()
        if child == 0:
            try:
                queue = Queue(self.root)

                def die(*args):
                    if moved:
                        rename(*args)
                    os.kill(os.getpid(), signal.SIGKILL)

                decisions.rename = die
                queue.decide(queue.rows[0], "Accept")
            finally:
                os._exit(1)
        self.assertEqual(os.WTERMSIG(os.waitpid(child, 0)[1]), signal.SIGKILL)
        self.start()

    def test_killed_before_the_move(self):
        self.accept_and_die(moved=False)
        self.assertEqual(self.r["status"], "Pending")
        self.assertEqual(self.src.read_bytes(), b"original")
        self.assertFalse(self.dst.exists())
        self.q.decide(self.r, "Accept")
        self.assertEqual(self.dst.read_bytes(), b"original")

    def test_killed_after_the_move_and_replayed(self):
        self.accept_and_die(moved=True)
        self.assertEqual(self.r["status"], "Moved")
        self.src.write_bytes(b"newcomer")
        with self.assertRaisesRegex(ValueError, "Reopen this decision first"):
            self.q.decide(self.r, "Accept")
        self.assertEqual(self.dst.read_bytes(), b"original")
        self.assertEqual(self.src.read_bytes(), b"newcomer")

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

    def test_exclusion_survives_reorder(self):
        self.q.decide(self.r, "Excluded")
        self.file.write_text(
            json.dumps(self.row | {"source": str(self.root / "other"), "id": "b"})
            + "\n"
            + json.dumps(self.row)
        )
        self.q.reload()
        other, excluded = self.q.rows
        self.assertEqual(other["status"], "Pending")
        self.assertEqual(excluded["status"], "Excluded")
        with self.assertRaises(ValueError):
            self.q.decide(excluded, "Accept")
        self.q.decide(excluded, "Reopen")
        self.assertEqual(excluded["status"], "Pending")

    def test_replaced_after_preview(self):
        stamp = self.q.preview(self.r, "Accept")
        self.assertFalse(self.dst.exists())
        copy = self.root / "copy"
        copy.write_bytes(self.src.read_bytes())
        copy.replace(self.src)
        with self.assertRaisesRegex(ValueError, "since preview"):
            self.q.decide(self.r, "Accept", stamp)
        self.assertFalse(self.dst.exists())

    def test_withdrawn_deferred(self):
        self.q.decide(self.r, "Deferred")
        self.file.write_text("")
        with self.assertRaises(ValueError):
            self.q.decide(self.r, "Accept")
        self.q.reload()
        with self.assertRaises(ValueError):
            self.q.decide(self.q.rows[0], "Accept")
        self.assertTrue(self.src.exists())

    def test_comparison_changed_after_preview(self):
        companion = self.root / "other"
        companion.write_bytes(b"edition")
        row = dict(self.row, related=[str(companion)])
        del row["revision"]
        hashes = [hashlib.sha256(b"edition").hexdigest()]
        row["revision"] = hashlib.sha256(
            json.dumps([row, hashes], sort_keys=True).encode()
        ).hexdigest()
        self.file.write_text(json.dumps(row))
        self.q.reload()
        r = self.q.rows[0]
        stamp = self.q.preview(r, "Accept")
        companion.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "comparison"):
            self.q.decide(r, "Accept", stamp)
        self.assertFalse(self.dst.exists())
        companion.write_bytes(b"edition")
        self.q.decide(r, "Accept")
        companion.unlink()
        self.q.decide(r, "Reopen")
        self.assertEqual(self.src.read_bytes(), b"original")

    def test_same_revision_different_proposal(self):
        self.q.decide(self.r, "Deferred")
        self.file.write_text(json.dumps(self.row | {"evidence": "different"}))
        with self.assertRaisesRegex(ValueError, "revision"):
            self.q.reload()

    def test_move_linked_group_across_restart(self):
        second = self.root / "second"
        second.write_bytes(b"original")
        rows = []
        for src, dst, peer in [
            (self.src, self.dst, second),
            (second, self.root / "filed", self.src),
        ]:
            row = dict(
                self.row,
                id=src.name,
                source=str(src),
                destination=str(dst),
                related=[str(peer)],
            )
            del row["revision"]
            row["revision"] = hashlib.sha256(
                json.dumps([row, [row["sha256"]]], sort_keys=True).encode()
            ).hexdigest()
            rows.append(row)
        self.file.write_text("\n".join(map(json.dumps, rows)))
        self.q.reload()
        self.q.decide(self.q.rows[0], "Accept")
        self.q.db.close()
        self.q.lock.close()
        self.start()
        self.q.decide(self.q.rows[1], "Accept")
        self.assertFalse(second.exists())
        for row in self.q.rows:
            self.q.decide(row, "Reopen")
        self.assertEqual(second.read_bytes(), self.src.read_bytes())
