import argparse
import contextlib
import datetime as dt
import io
import json
import runpy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


class QuotaTests(unittest.TestCase):
    def setUp(self):
        self.module = runpy.run_path("scripts/claude-quota")
        self.ns = self.module["history"].__globals__

    def test_missing_windows_status(self):
        for sample in (
            {"ts": 0, "five_hour": 12, "seven_day": None},
            {"ts": 0, "five_hour": None, "seven_day": 20},
        ):
            output = io.StringIO()
            with (
                patch.dict(
                    self.ns,
                    fetch=lambda sample=sample: sample,
                    record=lambda _: None,
                    history=lambda: [],
                ),
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(
                    self.module["cmd_status"](argparse.Namespace(json=False)), 0
                )
            self.assertIn("unknown", output.getvalue())
            self.assertNotIn("(in 0h00m)", output.getvalue())

    def test_missing_five_hour_has_no_burn_projection(self):
        with patch.dict(self.ns, history=lambda: [{"ts": 0, "five_hour": 10}]):
            self.assertIsNone(self.module["burn_rate"]({"ts": 1800, "five_hour": None}))

    def test_bounded_tail_and_incomplete_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "samples.jsonl"
            row = {"ts": 123, "five_hour": 10}
            path.write_bytes(
                b"\xc3\xa9" * self.ns["HISTORY_BYTES"]
                + b"\n"
                + json.dumps(row).encode()
                + b'\n[]\n{}\n{"ts":'
            )
            original_open = Path.open
            reads = []

            class BoundedReader:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    self.handle.close()

                def seek(self, *args):
                    return self.handle.seek(*args)

                def read(self, size=-1):
                    self.assert_bound(size)
                    reads.append(size)
                    return self.handle.read(size)

            def opened(target, *args, **kwargs):
                reader = BoundedReader()
                reader.handle = original_open(target, *args, **kwargs)
                reader.assert_bound = lambda size: self.assertGreaterEqual(size, 0)
                return reader

            with patch.dict(self.ns, SAMPLES=path), patch.object(Path, "open", opened):
                self.assertEqual(self.module["history"](), [row])
            self.assertLessEqual(sum(reads), self.ns["HISTORY_BYTES"] + 1)

    def test_tail_retains_last_2000_complete_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "samples.jsonl"
            path.write_text("".join(json.dumps({"ts": n}) + "\n" for n in range(2100)))
            with patch.dict(self.ns, SAMPLES=path):
                rows = self.module["history"]()
            self.assertEqual(len(rows), 2000)
            self.assertEqual(rows[0]["ts"], 100)
            self.assertEqual(rows[-1]["ts"], 2099)

    def wait_fixture(self, fetch, history=lambda: []):
        elapsed = [0]
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            elapsed[0] += seconds

        clock = SimpleNamespace(
            time=lambda: elapsed[0], monotonic=lambda: elapsed[0], sleep=sleep
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                self.ns,
                STATE=Path(tmp),
                WAIT_CAP=90,
                POLL=10,
                time=clock,
                fetch=fetch,
                history=history,
                record=lambda _: None,
                interactive_session=lambda: True,
            ),
            patch(
                "sys.stdin",
                io.StringIO('{"session_id":"fixture","error":"rate_limit"}'),
            ),
        ):
            output = io.StringIO()
            with contextlib.redirect_stderr(output):
                code = self.module["cmd_wait_reset"](argparse.Namespace())
        return code, output.getvalue(), elapsed[0]

    def test_exhausted_deadline_does_not_rewake(self):
        code, output, elapsed = self.wait_fixture(
            lambda: {"five_hour": 100, "five_hour_resets_at": 1000}
        )
        self.assertEqual(code, 0)
        self.assertNotIn("available again", output)
        self.assertLessEqual(elapsed, 90)

    def test_unavailable_endpoint_deadline_does_not_rewake(self):
        def failed():
            raise OSError("offline")

        code, output, elapsed = self.wait_fixture(failed)
        self.assertEqual(code, 0)
        self.assertNotIn("available again", output)
        self.assertLessEqual(elapsed, 90)

    def test_live_available_quota_rewakes(self):
        code, output, _ = self.wait_fixture(lambda: {"five_hour": 20, "seven_day": 50})
        self.assertEqual(code, 2)
        self.assertIn("available again", output)

    def test_offline_weekly_exhaustion_is_not_bypassed(self):
        def failed():
            raise OSError("offline")

        def history():
            return [
                {
                    "five_hour": 100,
                    "five_hour_resets_at": -100,
                    "seven_day": 100,
                    "seven_day_resets_at": 1000,
                }
            ]

        code, output, _ = self.wait_fixture(failed, history)
        self.assertEqual(code, 0)
        self.assertNotIn("available again", output)


class AllowanceTests(unittest.TestCase):
    def setUp(self):
        self.module = runpy.run_path("scripts/sinnix-allowance")
        self.now = 1800000000

    def test_weekly_only_and_unfinished_line(self):
        row = {"ts": self.now, "seven_day": 0, "seven_day_resets_at": self.now + 60}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "samples.jsonl"
            path.write_text(json.dumps(row) + "\n" + '{"ts":')
            reading = self.module["claude"](path)
        meter = self.module["meter"]
        self.assertEqual(meter("Claude", reading, self.now)["summary"], "7d 100%")
        self.assertTrue(meter("Claude", reading, self.now + 60)["stale"])

    def test_visible_grants(self):
        grant = self.module["grant"]
        header = "Received\tState\tBalance\tExpires\n"
        old = "Dec 1\tInactive\t$0.00 / $40.00\t-\n"
        fresh = "Jan 1\tActive\t$11.00 / $20.00\tFeb 1\n"
        self.assertEqual(grant("openai", header + old + fresh), "$11.00 active grants")
        self.assertEqual(grant("openai", header), "Check billing page")
        self.assertEqual(
            grant("claude", "$8.50 promotional credit available"), "$8.50 promotional"
        )
        self.assertEqual(grant("claude", "Sign in"), "Check billing page")

    def test_api_partial_cost_and_unavailable(self):
        usage = self.module["api_usage"]
        row = {"provider": "openai", "calls": 3, "priced": 2, "cost": 1230000000}
        reply = SimpleNamespace(stdout=json.dumps({"outcome": "ok", "value": [row]}))
        with patch("subprocess.run", return_value=reply):
            reading = usage(self.now)
            self.assertEqual(reading["openai"], "$1.23 partial · 3 calls")
            self.assertEqual(reading["claude"], "No indexed calls")
        with patch("subprocess.run", side_effect=FileNotFoundError):
            self.assertEqual(usage(self.now)["openai"], "Unavailable")

    def test_codex_window_duration_and_freshness(self):
        now = dt.datetime.fromtimestamp(self.now, dt.timezone.utc)
        limits = {
            "limit_id": "codex",
            "primary": {
                "window_minutes": 10080,
                "used_percent": 9,
                "resets_at": self.now + 86400,
            },
            "secondary": None,
        }
        event = {
            "timestamp": now.isoformat(),
            "type": "event_msg",
            "payload": {"type": "token_count", "rate_limits": limits},
        }
        with tempfile.TemporaryDirectory() as tmp:
            day = Path(tmp) / now.strftime("%Y/%m/%d")
            day.mkdir(parents=True)
            good = json.dumps(event)
            limits["limit_id"] = "other"
            (day / "rollout-fixture.jsonl").write_text(
                good + "\n" + json.dumps(event) + "\n"
            )
            reading = self.module["codex"](Path(tmp), self.now)
        meter = self.module["meter"]
        self.assertEqual(meter("Codex", reading, self.now)["summary"], "7d 91%")
        self.assertTrue(meter("Codex", reading, self.now + 3601)["stale"])


if __name__ == "__main__":
    unittest.main()
