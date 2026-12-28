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
        hook.remove_ended(self.base)
        self.assertFalse(any(tree.exists() for tree in self.trees[ENDED]))
        self.assertTrue(all(tree.exists() for tree in self.trees[OTHER]))
        self.assertEqual(list((self.base / ".ended").iterdir()), [])
        self.assertEqual(list((self.base / ".released").iterdir()), [])

    def scratchpad(self, number):
        tree = self.base / "s" / number / "scratchpad"
        tree.mkdir(parents=True)
        (tree / "draft").write_text("synthetic")
        return tree

    def test_the_numbered_scratchpad_ends_with_its_session(self):
        # Fixed numbers: a changed derivation fails here.
        mine = self.scratchpad("348403568522")
        other = self.scratchpad("313695402994")
        unknown = self.scratchpad("000000000001")
        self.assertTrue(self.end())
        hook.remove_ended(self.base)
        self.assertFalse(mine.parent.exists())
        self.assertTrue(other.exists() and unknown.exists())

    def test_another_session_using_a_file_holds_it(self):
        # A waiting queue entry names the file; a server only has it open.
        script = self.trees[ENDED][0] / "scratchpad" / "draft"
        clean = {k: v for k, v in os.environ.items() if "CLAUDE" not in k}
        wait = "import sys; print(flush=True); sys.stdin.read()"
        for command, options in (
            ([sys.executable, "-c", wait, f"run {script} --all"], {}),
            ([sys.executable, "-c", wait], {"stderr": script.open("a")}),
        ):
            with self.subTest(command[3:]):
                process = subprocess.Popen(
                    command,
                    cwd="/",
                    env=clean | {"CLAUDE_CODE_SESSION_ID": OTHER},
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    **options,
                )
                if options:
                    options["stderr"].close()
                try:
                    process.stdout.readline()
                    self.assertTrue(self.end())
                    hook.remove_ended(self.base)
                    self.assertTrue(script.exists())
                finally:
                    process.communicate()
        hook.remove_ended(self.base)
        self.assertFalse(script.exists())

    def test_work_only_in_the_numbered_scratchpad_keeps_the_session(self):
        checkout = self.scratchpad("348403568522") / "checkout"
        checkout.mkdir()
        self.git(checkout, "init", "-q", "-b", "master")
        (checkout / "file").write_text("one")
        self.assertTrue(self.end())
        hook.remove_ended(self.base)
        self.assertTrue((checkout / "file").exists())
        self.assertTrue(all(tree.exists() for tree in self.trees[ENDED]))
        self.assertIn("uncommitted", (self.base / ".ended" / ENDED).read_text())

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
        checkout = self.trees[ENDED][1] / "checkout"
        checkout.mkdir()
        self.git(checkout, "init", "-q", "-b", "master")
        (checkout / "file").write_text("one")
        self.git(checkout, "add", "file")
        self.git(checkout, "commit", "-qm", "one")
        (checkout / "file").write_text("uncommitted")
        self.assertTrue(self.end())
        hook.remove_ended(self.base)
        self.assertEqual((checkout / "file").read_text(), "uncommitted")
        self.assertTrue((self.base / ".ended" / ENDED).exists())

        self.git(checkout, "checkout", "-q", "--detach")
        self.git(checkout, "commit", "-qam", "detached")
        hook.remove_ended(self.base)
        self.assertTrue(checkout.exists())

        self.git(checkout, "branch", "kept-work")
        hook.remove_ended(self.base)
        self.assertTrue(all(tree.exists() for tree in self.trees[ENDED]))
        self.assertIn(
            "commits not on a remote", (self.base / ".ended" / ENDED).read_text()
        )

    def origin(self):
        origin = self.root / "origin"
        origin.mkdir()
        self.git(origin, "init", "-q", "-b", "master")
        (origin / "file").write_text("base")
        self.git(origin, "add", "file")
        self.git(origin, "commit", "-qm", "published")
        return origin

    def test_clone_keeps_unpushed_side_branch_until_published(self):
        origin = self.origin()
        clone = self.trees[ENDED][1] / "checkout"
        self.git(self.root, "clone", "-q", origin, clone)
        self.git(clone, "switch", "-c", "topic")
        (clone / "file").write_text("unique")
        self.git(clone, "commit", "-qam", "local")
        self.git(clone, "switch", "master")
        self.end()
        hook.remove_ended(self.base)
        self.assertTrue(all(tree.exists() for tree in self.trees[ENDED]))
        self.assertIn(
            "commits not on a remote", (self.base / ".ended" / ENDED).read_text()
        )
        self.git(clone, "push", "origin", "topic")
        hook.remove_ended(self.base)
        self.assertFalse(any(tree.exists() for tree in self.trees[ENDED]))

    def test_stash_keeps_clean_clone(self):
        clone = self.trees[ENDED][0] / "checkout"
        self.git(self.root, "clone", "-q", self.origin(), clone)
        (clone / "file").write_text("unique")
        self.git(clone, "stash", "push")
        self.end()
        hook.remove_ended(self.base)
        self.assertIn("local stash", (self.base / ".ended" / ENDED).read_text())
        self.assertTrue(all(tree.exists() for tree in self.trees[ENDED]))

    def test_worktree_can_release_when_branch_survives_elsewhere(self):
        origin = self.origin()
        checkout = self.trees[ENDED][1] / "linked"
        self.git(origin, "worktree", "add", "--detach", checkout)
        self.git(checkout, "commit", "--allow-empty", "-qm", "detached")
        self.end()
        hook.remove_ended(self.base)
        self.assertTrue(checkout.exists())
        self.git(checkout, "branch", "saved")
        hook.remove_ended(self.base)
        self.git(origin, "rev-parse", "--verify", "saved")
        self.assertFalse(any(tree.exists() for tree in self.trees[ENDED]))
        self.assertEqual(list((self.base / ".ended").iterdir()), [])

    def test_a_resumed_session_keeps_its_scratch(self):
        """The resumed claude process is no holder; its SessionStart clears the end."""
        self.end()
        environment = {**os.environ, "CLAUDE_CODE_TMPDIR": str(self.root)}
        environment.pop("CLAUDE_CODE_SESSION_ID", None)
        subprocess.run(
            [sys.executable, str(HOOK), "--started"],
            input=json.dumps({"session_id": ENDED, "source": "resume"}),
            text=True,
            env=environment,
            check=True,
        )
        self.assertFalse((self.base / ".ended" / ENDED).exists())
        self.end(OTHER)
        hook.remove_ended(self.base)
        self.assertTrue(all(tree.exists() for tree in self.trees[ENDED]))
        self.assertFalse(any(tree.exists() for tree in self.trees[OTHER]))

    def test_a_resume_during_a_pass_wins_over_removal(self):
        self.end()
        snapshot = hook.processes()
        hook.on_session_start({"session_id": ENDED}, self.base)
        self.assertEqual(hook.release(self.base, ENDED, snapshot), "resumed")
        self.assertTrue(all(tree.exists() for tree in self.trees[ENDED]))

    def test_a_new_end_reevaluates_recorded_retention(self):
        marker = self.base / ".ended" / ENDED
        self.end()
        marker.write_text("checkout: uncommitted changes\n")
        self.end()
        self.assertEqual(marker.read_text(), "")

    def test_failed_removal_keeps_the_end_marker_for_retry(self):
        self.assertTrue(self.end())
        with patch.object(hook.shutil, "rmtree"):
            hook.remove_ended(self.base)
        self.assertTrue((self.base / ".ended" / ENDED).exists())
        self.assertEqual(len(list((self.base / ".released").iterdir())), 2)
        hook.remove_ended(self.base)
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
                hook.remove_ended(self.base)
                self.assertTrue(all(tree.exists() for tree in self.trees[ENDED]))
                # A transient holder is not recorded as retained work.
                self.assertEqual((self.base / ".ended" / ENDED).read_text(), "")
                process.kill()
                process.wait()
        # The next session's end takes the straggler's session along.
        self.end(OTHER)
        hook.remove_ended(self.base)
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
