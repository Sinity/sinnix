"""A Claude Code session's scratch ends with the session, on synthetic trees."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

HOOK = Path(sys.argv[1])
del sys.argv[1]
spec = importlib.util.spec_from_file_location("sessionend_scratch", HOOK)
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)

ENDED = "11111111-2222-4333-8444-555555555555"
OTHER = "66666666-7777-4888-9999-aaaaaaaaaaaa"


class SessionScratch(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.base = self.root / f"claude-{os.getuid()}"
        self.trees = {}
        for session in (ENDED, OTHER):
            for group in ("-realm-project-x", "session-tmp"):
                tree = self.base / group / session / "scratchpad"
                tree.mkdir(parents=True)
                (tree / "draft").write_text("synthetic")
                self.trees.setdefault(session, []).append(tree.parent)

    def end(self, session=ENDED):
        return hook.on_session_end({"session_id": session}, self.base)

    def test_an_ended_session_loses_its_trees_and_no_other(self):
        self.assertTrue(self.end())
        hook.remove_ended(self.base, wait=0)
        self.assertFalse(any(tree.exists() for tree in self.trees[ENDED]))
        self.assertTrue(all(tree.exists() for tree in self.trees[OTHER]))
        self.assertEqual(list((self.base / ".ended").iterdir()), [])
        self.assertEqual(list((self.base / ".released").iterdir()), [])

    def git(self, checkout, *args):
        subprocess.run(
            ["git", "-C", str(checkout), *args],
            check=True,
            capture_output=True,
            env={
                **os.environ,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "Fixture",
                "GIT_AUTHOR_EMAIL": "fixture@example.test",
                "GIT_COMMITTER_NAME": "Fixture",
                "GIT_COMMITTER_EMAIL": "fixture@example.test",
            },
        )

    def test_a_checkout_with_work_only_here_keeps_the_session(self):
        """Breaks if ending a session deletes uncommitted work, or commits on
        no branch, in a checkout made inside its scratch; or keeps a checkout
        whose work is on a branch."""
        checkout = self.trees[ENDED][1] / "checkout"
        checkout.mkdir()
        self.git(checkout, "init", "-q", "-b", "master")
        (checkout / "file").write_text("one")
        self.git(checkout, "add", "file")
        self.git(checkout, "commit", "-qm", "one")
        (checkout / "file").write_text("uncommitted")
        self.assertTrue(self.end())
        hook.remove_ended(self.base, wait=0)
        self.assertEqual((checkout / "file").read_text(), "uncommitted")
        self.assertTrue((self.base / ".ended" / ENDED).exists())

        self.git(checkout, "checkout", "-q", "--detach")
        self.git(checkout, "commit", "-qam", "detached")
        hook.remove_ended(self.base, wait=0)
        self.assertTrue(checkout.exists())

        self.git(checkout, "branch", "kept-work")
        hook.remove_ended(self.base, wait=0)
        self.assertFalse(any(tree.exists() for tree in self.trees[ENDED]))
        self.assertEqual(list((self.base / ".ended").iterdir()), [])

    def test_failed_removal_keeps_the_end_marker_for_retry(self):
        self.assertTrue(self.end())
        with patch.object(hook.shutil, "rmtree"):
            hook.remove_ended(self.base, wait=0)
        self.assertTrue((self.base / ".ended" / ENDED).exists())
        self.assertEqual(len(list((self.base / ".released").iterdir())), 2)
        hook.remove_ended(self.base, wait=0)
        self.assertEqual(list((self.base / ".ended").iterdir()), [])
        self.assertEqual(list((self.base / ".released").iterdir()), [])

    def test_a_process_still_in_the_session_keeps_it_until_the_next_end(self):
        for holder in (
            {"env": {**os.environ, "CLAUDE_CODE_SESSION_ID": ENDED}},
            {"cwd": self.trees[ENDED][1]},
        ):
            with self.subTest(holder=sorted(holder)):
                process = subprocess.Popen(["sleep", "60"], **holder)
                self.addCleanup(process.kill)
                self.end()
                hook.remove_ended(self.base, wait=0)
                self.assertTrue(all(tree.exists() for tree in self.trees[ENDED]))
                self.assertTrue((self.base / ".ended" / ENDED).exists())
                process.kill()
                process.wait()
        # The next session's end takes the straggler's session along.
        self.end(OTHER)
        hook.remove_ended(self.base, wait=0)
        for session in (ENDED, OTHER):
            self.assertFalse(any(tree.exists() for tree in self.trees[session]))

    def test_malformed_events_change_nothing(self):
        for payload in ({}, {"session_id": "../x"}, {"session_id": 7}):
            self.assertFalse(hook.on_session_end(payload, self.base))
        self.assertFalse((self.base / ".ended").exists())
        link = self.base / "linked"
        link.symlink_to(self.base / "-realm-project-x", target_is_directory=True)
        self.assertEqual(
            sorted(hook.session_trees(self.base, ENDED)), sorted(self.trees[ENDED])
        )

    def test_the_hook_returns_at_once_and_its_remover_finishes(self):
        environment = {**os.environ, "CLAUDE_CODE_TMPDIR": str(self.root)}
        environment.pop("CLAUDE_CODE_SESSION_ID", None)
        started = time.monotonic()
        subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps({"session_id": ENDED, "reason": "other"}),
            text=True,
            env=environment,
            check=True,
        )
        self.assertLess(time.monotonic() - started, 5)
        deadline = time.monotonic() + 20
        while (
            any(t.exists() for t in self.trees[ENDED]) and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        self.assertFalse(any(tree.exists() for tree in self.trees[ENDED]))
        self.assertTrue(all(tree.exists() for tree in self.trees[OTHER]))


if __name__ == "__main__":
    unittest.main()
