"""Offline provider fixtures. Run with python3 flake/tests/direct_llm_api.py."""

import contextlib
import http.client
import http.server
import io
import json
import os
from pathlib import Path
import runpy
import tempfile
import threading
import unittest
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "dots/_ai/skills/direct-llm-api/scripts/sinnix-llm"
)
KEY = "fixture-api-secret"


class Provider(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.requests.append(
            (
                self.path,
                dict(self.headers),
                self.rfile.read(int(self.headers["Content-Length"])),
            )
        )
        status, length, body = self.server.replies.pop(0)
        self.send_response(status)
        self.send_header("Content-Length", str(length))
        self.send_header("Request-Id", "fixture-request")
        self.send_header("Retry-After", "0")
        self.send_header("Set-Cookie", KEY)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class DirectApiTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.server = http.server.HTTPServer(("127.0.0.1", 0), Provider)
        self.server.requests = []
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.main = runpy.run_path(str(SCRIPT))["main"]

    def call(self, endpoint, request, replies, *flags):
        request_file = Path(self.temp.name) / "request.json"
        request_file.write_text(json.dumps(request))
        self.server.replies = replies
        stdout = io.TextIOWrapper(io.BytesIO())
        with (
            patch.dict(self.main.__globals__, CAPTURE_ROOT=Path(self.temp.name)),
            patch.dict(
                os.environ,
                {"OPENAI_API_KEY": KEY, "ANTHROPIC_API_KEY_MANUAL": KEY},
                clear=True,
            ),
            patch("sys.argv", [str(SCRIPT), endpoint, str(request_file), *flags]),
            patch(
                "http.client.HTTPSConnection",
                lambda host, timeout: http.client.HTTPConnection(
                    "127.0.0.1", self.server.server_port, timeout=timeout
                ),
            ),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = self.main()
        lane = Path(self.temp.name) / "direct-llm-api"
        daily = next(lane.glob("direct-llm-api-????????.jsonl"))
        self.assertEqual(lane.stat().st_mode & 0o777, 0o700)
        self.assertEqual(daily.stat().st_mode & 0o777, 0o600)
        capture = daily.read_text()
        self.assertNotIn(KEY, capture)
        return (
            code,
            stdout.buffer.getvalue(),
            [json.loads(line)["payload"] for line in capture.splitlines()],
        )

    def test_responses_retry_and_capture(self):
        error = b'{"error":"busy"}'
        result = b'{"output":[],"usage":{"input_tokens":12,"output_tokens":3}}'
        code, stdout, rows = self.call(
            "responses",
            {"input": "blue"},
            [(429, len(error), error), (200, len(result), result)],
            "--model",
            "fixture-model",
            "--retries",
            "1",
        )
        self.assertEqual((code, stdout), (0, result))
        self.assertEqual([row["phase"] for row in rows], ["request", "result"] * 2)
        self.assertEqual([row["attempt"] for row in rows], [1, 1, 2, 2])
        self.assertEqual(len({row["call_id"] for row in rows}), 1)
        self.assertTrue(all(row["polylogue"] == "not_ingested" for row in rows))
        path, headers, body = self.server.requests[0]
        self.assertEqual(path, "/v1/responses")
        self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
        self.assertEqual(
            json.loads(body),
            {"input": "blue", "model": "fixture-model", "store": False},
        )
        self.assertEqual(rows[0]["body"]["data"].encode(), body)
        self.assertEqual(rows[1]["body"]["data"].encode(), error)
        self.assertEqual(rows[3]["body"]["data"].encode(), result)
        self.assertEqual(rows[3]["completeness"], "complete")

    def test_messages_partial_result_and_reflected_key(self):
        body = (KEY + " response prefix").encode()
        code, stdout, rows = self.call(
            "messages", {"model": "fixture"}, [(200, 100, body)]
        )
        path, headers, _ = self.server.requests[0]
        self.assertEqual(path, "/v1/messages")
        self.assertEqual(headers["x-api-key"], KEY)
        self.assertEqual(headers["anthropic-version"], "2023-06-01")
        self.assertEqual((code, stdout), (1, b""))
        self.assertEqual(rows[1]["completeness"], "partial")
        self.assertEqual(rows[1]["transport_error"], "IncompleteRead")
        self.assertTrue(rows[1]["credentials_redacted"])
        self.assertEqual(rows[1]["body"]["data"], "[redacted] response prefix")

    def test_decisions_sends_a_single_shared_request(self):
        request = {
            "model": "gpt-6-luna",
            "input": "blue glass bottle",
            "questions": [
                {"type": "predicate", "name": "blue", "instructions": "Is it blue?"},
                {"type": "predicate", "name": "glass", "instructions": "Is it glass?"},
            ],
        }
        result = b'{"answers":[]}'
        code, stdout, _ = self.call("decisions", request, [(200, len(result), result)])
        self.assertEqual((code, stdout), (0, result))
        [(path, _, body)] = self.server.requests
        self.assertEqual(path, "/v1/decisions")
        self.assertEqual(json.loads(body), request)


if __name__ == "__main__":
    unittest.main()
