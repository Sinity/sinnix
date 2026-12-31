"""Start a Polylogue release on a copy of the live state, inside a lab.

Do what an activation does: open the state, convert its durable files, work on
it for the given time, answer searches, stop and start again. The release fails
if it cannot, or if a record that was in a durable file is gone or has another
content. The index can be built again and is not compared.
"""

import json
import os
import signal
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path

WORDS = ("error", "the", "test")


class Refused(Exception):
    pass


class Release:
    def __init__(self, binary, home, work, seconds):
        self.command = [str(binary), "--archive", str(home)]
        self.log = work / "daemon.log"
        # Polylogue reads the Git checkout it is called from, which can be one
        # whose files the lab does not have.
        self.cwd = work
        self.seconds = seconds

    def require_verifier(self):
        try:
            sp.run(
                [*self.command, "dev", "verify", "--help"],
                cwd=self.cwd,
                capture_output=True,
                timeout=60,
                check=True,
            )
        except (OSError, sp.SubprocessError):
            raise Refused(
                "need Polylogue with dev verify (6adfe68e7b or its integrated release)"
            ) from None

    def verify(self, stage, before=None, *, timeout=None):
        """Use the same product verdict on the running or stopped copy."""
        args = (
            ["status", "--verify", "--deadline", "none"]
            if before is None
            else ["dev", "verify", self.command[2], "--against", str(before)]
        )
        try:
            reply = sp.run(
                [*self.command, *args, "--json"],
                cwd=self.cwd,
                capture_output=True,
                text=True,
                timeout=self.seconds if timeout is None else timeout,
            )
        except sp.TimeoutExpired:
            raise Refused(f"{stage}: the verification does not end in time") from None
        if reply.returncode:
            raise Refused(
                f"{stage}: the verification ended with {reply.returncode}:"
                f" {(reply.stderr or reply.stdout).strip()[-300:]}"
            )
        try:
            answer = json.loads(reply.stdout)
            if before is None:
                answer = answer["value"]["verification"]
            if answer["recovery"]["complete"] is not True or answer["problems"] != []:
                raise Refused(f"{stage}: incomplete archive")
        except (ValueError, KeyError, TypeError):
            raise Refused(
                f"{stage}: need Polylogue with dev verify and recovery.complete"
                " (6adfe68e7b or its integrated release)"
            ) from None

    def ask(self, *args):
        """Return why there is no answer, or None when there is one."""
        try:
            reply = sp.run(
                [*self.command, *args, "--json"],
                cwd=self.cwd,
                capture_output=True,
                text=True,
                timeout=60,
            )
            answer = json.loads(reply.stdout)
        except sp.TimeoutExpired:
            return "no reply within 60 s"
        except ValueError:
            return reply.stderr.strip()[-300:] or f"exit {reply.returncode}"
        # The exit status also tells of known problems, such as a file that
        # cannot be read; the outcome tells whether there is an answer.
        if answer.get("outcome") == "error":
            return json.dumps(answer.get("error"))[:300]
        return None

    def start(self):
        with self.log.open("ab") as log:
            return sp.Popen(
                [*self.command, "daemon", "--no-sources"],
                cwd=self.cwd,
                stdout=log,
                stderr=log,
            )

    def serve(self, stage, work=False, verify=False):
        """Start as a service, with `work` go on for the whole time, answer, stop."""
        began = time.monotonic()
        deadline = began + self.seconds
        daemon = self.start()
        try:
            while self.ask("status"):
                if daemon.poll() is not None:
                    raise Refused(f"{stage}: the daemon ended with {daemon.returncode}")
                if time.monotonic() > deadline:
                    raise Refused(f"{stage}: no answer in time")
                time.sleep(0.2)
            answered = time.monotonic() - began
            if work:
                try:
                    code = daemon.wait(timeout=max(0, deadline - time.monotonic()))
                    raise Refused(f"{stage}: the daemon ended with {code}")
                except sp.TimeoutExpired:
                    pass
            for word in WORDS:
                asked = time.monotonic()
                # Nothing of the copy is in memory yet. Whether the release
                # answers is asked here, not how fast it reads a cold disk.
                if problem := self.ask(word, "--deadline", "50000"):
                    raise Refused(
                        f"{stage}: the search for {word!r} fails after"
                        f" {time.monotonic() - asked:.1f} s: {problem}"
                    )
            if verify:
                self.verify(stage)
            daemon.send_signal(signal.SIGTERM)
            try:
                code = daemon.wait(timeout=120)
            except sp.TimeoutExpired:
                raise Refused(f"{stage}: the daemon does not stop") from None
            if code != 0:
                raise Refused(f"{stage}: the daemon stopped with {code}")
        finally:
            if daemon.poll() is None:
                daemon.kill()
                daemon.wait()
        print(f"{stage}: answered after {answered:.0f} s", flush=True)


def share(source, target):
    """Copy a file without writing its bytes again.

    Btrfs shares blocks only between files that agree on No_COW, which can
    differ within one archive. Without sharing, the copy would take the
    archive's size, so refuse it.
    """
    target.touch()
    flags = sp.run(["lsattr", source], capture_output=True, text=True).stdout
    if "C" in flags.split(" ")[0]:
        sp.run(["chattr", "+C", target], check=True)
    sp.run(["cp", "--reflink=always", source, target], check=True)


def rehearse(binary, home, seconds, verify_seconds, index_rebuild):
    with tempfile.TemporaryDirectory(dir=home.parent) as directory:
        work = Path(directory)
        release = Release(binary, home, work, seconds)
        release.require_verifier()
        before = work / "before"
        (before / "archive").mkdir(parents=True)
        # Keep the committed WAL with each file. Polylogue reads the cut
        # without checkpointing it or interpreting a rebuilt index as evidence.
        for file in (home / "archive").glob("*.db*"):
            if not file.name.endswith("-shm"):
                share(file, before / "archive" / file.name)
        try:
            for stage in ("first start", "second start"):
                release.serve(stage, work=stage == "first start")
                # With no durable migration the final comparison covers both
                # starts against the original cut, including its committed WAL.
                if index_rebuild and stage == "first start":
                    print("index rebuild: comparing after restart", flush=True)
                    continue
                began = time.monotonic()
                release.verify(stage, before, timeout=verify_seconds)
                print(
                    f"{stage} verification took {time.monotonic() - began:.1f} s",
                    flush=True,
                )
        except Refused:
            if release.log.exists():
                sys.stderr.write(release.log.read_text(errors="replace")[-4000:])
            raise


def main(binary, seconds, verify_seconds=3600, *, index_rebuild=False):
    began = time.monotonic()
    home = Path(os.environ["LAB_STATE"]) / "data/polylogue"
    try:
        with tempfile.TemporaryDirectory() as runtime:
            os.environ.setdefault("XDG_RUNTIME_DIR", runtime)
            rehearse(
                Path(binary), home, int(seconds), int(verify_seconds), index_rebuild
            )
    except Refused as refused:
        sys.exit(f"VERDICT FAIL rehearse-upgrade {refused}")
    print(f"VERDICT PASS rehearse-upgrade {time.monotonic() - began:.0f}s", flush=True)


if __name__ == "__main__":
    args = sys.argv[1:]
    rebuild = args[-1:] == ["--index-rebuild"]
    main(*(args[:-1] if rebuild else args), index_rebuild=rebuild)
