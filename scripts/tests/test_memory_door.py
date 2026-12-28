# @sinnix-package: skip
import fcntl
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

DOOR = Path(__file__).resolve().parents[1] / "memory-door"


class MemoryDoor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.psi = self.root / "psi"
        self.psi.write_text("full avg10=0 avg60=0\n")
        mem = self.root / "mem"
        mem.write_text(f"MemAvailable: {24 << 20} kB\n")
        self.env = dict(
            os.environ,
            XDG_RUNTIME_DIR=tmp.name,
            MEMORY_DOOR_DIR=tmp.name,
            MEMORY_DOOR_PSI=str(self.psi),
            MEMORY_DOOR_MEMINFO=str(mem),
            MEMORY_DOOR_SETTLE="0.01",
        )

    def start(self, code, *, operation="", line="", **kwargs):
        p = subprocess.Popen(
            [sys.executable, DOOR, "9", sys.executable, "-c", code],
            cwd=self.root,
            env=dict(self.env, AGENTCTL_OPERATION=operation, MEMORY_DOOR_CLASS=line),
            **kwargs,
        )
        self.addCleanup(self.stop, p)
        return p

    @staticmethod
    def stop(p):
        if p.poll() is None:
            p.terminate()
            p.wait(timeout=5)

    def wait_for_line(self, line):
        path = self.root / f"line-{line}"
        for _ in range(500):
            if path.exists():
                with path.open("a") as probe:
                    try:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return
            time.sleep(0.01)
        self.fail(f"no waiter in {line}")

    def test_burst_yields_to_each_other_line_before_repeating(self):
        def record(name, **options):
            return self.start(f"open('order','a').write('{name}')", **options)

        first = self.start(
            "print('ready', flush=True); input()",
            operation="lean_lake",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        with first.stdin, first.stdout:
            self.assertEqual(first.stdout.readline(), b"ready\n")
            jobs = [
                record("R", operation=op)
                for op in ["lefttosolve_research", "lefttosolve_lean", "lean_lake"] * 2
            ]
            self.wait_for_line("research")
            jobs.append(record("B", operation="focused"))
            self.wait_for_line("build")
            jobs.append(record("L", line="landing"))
            self.wait_for_line("landing")
            first.stdin.write(b"done\n")
            first.stdin.flush()
            self.assertEqual(first.wait(timeout=10), 0)
        for job in jobs:
            self.assertEqual(job.wait(timeout=10), 0)
        self.assertEqual((self.root / "order").read_text(), "LBRRRRRR")

    def test_cancelled_line_and_old_holder(self):
        with (self.root / "door").open("a") as old:
            fcntl.flock(old, fcntl.LOCK_EX)
            (self.root / "last-class").write_text("research")
            dead = self.start("exit(1)", operation="gate_check")
            self.wait_for_line("landing")
            dead.kill()
            dead.wait(timeout=5)
            build = self.start("exit(23)")
            self.wait_for_line("build")
            self.assertIsNone(build.poll())
        self.assertEqual(build.wait(timeout=5), 23)

    def test_stalled_line_cannot_block_a_free_host(self):
        (self.root / "last-class").write_text("research")
        with (self.root / "line-landing").open("a") as stopped:
            fcntl.flock(stopped, fcntl.LOCK_EX)
            build = self.start("exit(13)")
            self.assertEqual(build.wait(timeout=5), 13)

    def test_foreground_exclusion_and_exit(self):
        with open(self.root / "outer", "w") as outer:
            first = self.start(
                f"import os; os.fstat({outer.fileno()}); "
                "open('ready','w').close(); input(); exit(19)",
                stdin=subprocess.PIPE,
                pass_fds=(outer.fileno(),),
            )
            try:
                for _ in range(200):
                    if (self.root / "ready").exists():
                        break
                    time.sleep(0.01)
                self.assertTrue((self.root / "ready").exists())
                second = self.start("exit(7)")
                with self.assertRaises(subprocess.TimeoutExpired):
                    second.wait(timeout=0.35)
                first.stdin.write(b"done\n")
                first.stdin.flush()
                self.assertEqual(first.wait(timeout=5), 19)
                self.assertEqual(second.wait(timeout=5), 7)
            finally:
                first.stdin.close()

    def test_drain_old_job_then_check_pressure(self):
        with open(self.root / "running", "a") as old:
            fcntl.flock(old, fcntl.LOCK_SH)
            job = self.start("exit(0)")
            with self.assertRaises(subprocess.TimeoutExpired):
                job.wait(timeout=0.35)
            self.psi.write_text("full avg10=30 avg60=30\n")
        with self.assertRaises(subprocess.TimeoutExpired):
            job.wait(timeout=0.35)
        self.psi.write_text("full avg10=0 avg60=0\n")
        self.assertEqual(job.wait(timeout=5), 0)

    def test_child_keeps_turn_after_supervisor_dies(self):
        first = self.start(
            "print('ready', flush=True); input()",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        try:
            self.assertEqual(first.stdout.readline(), b"ready\n")
            first.kill()
            first.wait(timeout=5)
            second = self.start("exit(0)")
            with self.assertRaises(subprocess.TimeoutExpired):
                second.wait(timeout=0.35)
            first.stdin.write(b"done\n")
            first.stdin.flush()
            self.assertEqual(second.wait(timeout=5), 0)
        finally:
            first.stdin.close()
            first.stdout.close()


if __name__ == "__main__":
    unittest.main()
