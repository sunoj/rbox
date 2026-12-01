# Instabox HTTP 409 classification through a real local HTTP server, fleet views and the CLI.
# Fixture names only (box-c, example.ts.net); no live API call and no user configuration.
import contextlib
import http.server
import io
import json
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from rbox import cli, config, fleet, reachability
from rbox.instabox import api, conflict
from rbox.task_outputs import download
from rbox.tasks import client
from rbox.tasks.model import Spec
from rbox.tasks.snapshot import journal, task_directory
import test_core

MACHINE = "m_example0000"
MACHINE_BODY = {"id": MACHINE, "name": "box-c", "state": "running",
                "createdAt": "2026-10-01T00:00:00Z", "guestUser": "user"}
COOLING = {"error": {"code": "machine_cooling_down", "message": "machine is cooling down",
                     "cooldownUntil": "2026-11-11T14:05:00Z"}}


KEY = "e" * 32
BUSY = json.dumps({"error": "machine is busy"}).encode()


def serve(case: unittest.TestCase, conflict_body: bytes, calls: list[str] | None = None,
          retry_after: str | None = None) -> str:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            (calls if calls is not None else []).append("GET")
            self.reply(200, json.dumps(MACHINE_BODY).encode())

        def do_POST(self) -> None:
            (calls if calls is not None else []).append("POST")
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.reply(409, conflict_body)

        def reply(self, code: int, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            if code == 409 and retry_after:
                self.send_header("Retry-After", retry_after)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    case.addCleanup(server.server_close)
    case.addCleanup(server.shutdown)
    return f"http://127.0.0.1:{server.server_port}"


class ClassifyTests(unittest.TestCase):
    def test_body_shapes(self) -> None:
        cases = [
            (COOLING, "cooldown", "cooling down until 2026-11-11T14:05:00Z: machine is cooling down"),
            ({"message": "Machine is in cooldown until 2026-11-11T14:05:00Z"}, "cooldown",
             "cooling down until 2026-11-11T14:05:00Z: Machine is in cooldown until 2026-11-11T14:05:00Z"),
            ({"error": "machine is busy"}, "busy", "busy: machine is busy"),
            ({"unexpected": 1}, "busy", "busy"),
        ]
        for body, step, detail in cases:
            self.assertEqual(conflict.classify(json.dumps(body).encode())[:2], (step, detail))
        self.assertEqual(conflict.classify(b"conflict", "120")[:2],
                         ("busy", "busy (retry after 120s): conflict"))
        self.assertEqual(conflict.classify(json.dumps({"error": "coolant pump busy"}).encode())[0], "busy")

    def test_retry_time_comes_from_until_or_retry_after(self) -> None:
        stamp = datetime(2026, 11, 11, 14, 5, tzinfo=timezone.utc).timestamp()
        self.assertEqual(conflict.classify(json.dumps(COOLING).encode())[2], stamp)
        retry_at = conflict.classify(b"conflict", "120")[2]
        assert retry_at is not None
        self.assertAlmostEqual(retry_at, time.time() + 120, delta=5)
        self.assertIsNone(conflict.classify(BUSY)[2])

    def test_detail_is_bounded_and_sanitized(self) -> None:
        secret = "ibk_" + "s" * 40
        body = json.dumps({"message": f"busy\x1b[31m {secret} ssh-ed25519 QUFBQUFB\n" + "x" * 500})
        step, detail, _ = conflict.classify(body.encode())
        self.assertEqual(step, "busy")
        self.assertLessEqual(len(detail), 200)
        self.assertNotIn(secret, detail)
        self.assertNotIn("QUFBQUFB", detail)
        self.assertTrue(detail.isprintable())
        split = conflict.sanitize("key ibk_abc\x00defghijklmnop end")
        self.assertEqual(split, "key [redacted] end")


class ConflictFleetTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        key = self.root / "api-key"
        key.write_text("ibk_example0000\n")
        key.chmod(0o600)
        config.config_path().write_text(
            f'[instabox]\napi_key_file="{key}"\n[[box]]\nname="box-c"\n'
            f'via="instabox"\nmachine="{MACHINE}"\ntrust="low"\nrepos=["demo"]\n')
        self.box = config.load()[0]

    def test_post_409_is_a_provider_step_not_unclassified(self) -> None:
        base = serve(self, json.dumps(COOLING).encode())
        with patch.object(api, "BASE_URL", base), self.assertRaises(conflict.ProviderBusy) as raised:
            api.Client("ibk_example0000").certificate(MACHINE, "ssh-ed25519 Zml4dHVyZQ==")
        self.assertEqual(raised.exception.reachability_step, "cooldown")
        self.assertEqual(reachability.failing_step(raised.exception), "cooldown")
        wrapped = reachability.ProbeError(raised.exception, 0.0)
        self.assertEqual(wrapped.step, "cooldown")
        self.assertEqual(reachability.failing_step(RuntimeError("x")), "unclassified")
        self.assertTrue(client.transient(raised.exception))
        self.assertEqual(client.observation_error(raised.exception)["classification"], "cooldown")

    def test_list_and_status_json_show_the_cooldown(self) -> None:
        base = serve(self, json.dumps(COOLING).encode())
        output = io.StringIO()
        with patch.object(api, "BASE_URL", base), patch.object(fleet.State, "is_reset", return_value=False), \
                patch.object(cli.shutil, "which", return_value=None), contextlib.redirect_stdout(output):
            self.assertEqual(cli.status_boxes(), 0)
            self.assertEqual(cli.list_boxes(), 0)
        status = json.loads(output.getvalue().splitlines()[0])["boxes"][0]
        self.assertEqual(status["probe_step"], "cooldown")
        self.assertIn("cooling down until 2026-11-11T14:05:00Z", status["probe"])
        self.assertIn(" instabox API POST failed (HTTP 409): "
                      "cooling down until 2026-11-11T14:05:00Z", output.getvalue())
        self.assertNotIn("cooldown: instabox", output.getvalue())
        self.assertNotIn("unclassified", output.getvalue())


class LockoutObservationTests(unittest.TestCase):
    """rbox task --wait and task-fetch against a box whose provider answers 409."""
    def setUp(self) -> None:
        ConflictFleetTests.setUp(self)  # type: ignore[arg-type]
        created = datetime(2026, 10, 1, tzinfo=timezone.utc).isoformat()
        spec = Spec(KEY, "box-c", "builder", "demo", "b" * 40, ("true",), (), 1, "c" * 64, 0, 1,
                    outputs=("out",))
        journal().accept(spec, "d" * 64, "LOCAL_PENDING")
        journal().bind(KEY, json.dumps([MACHINE, created]), "boot-a")
        journal().observed(KEY, "RUNNING", None, "running before the lockout")
        task_directory(KEY).mkdir(parents=True)
        self.calls: list[str] = []

    def observe(self, timeout: float) -> tuple[dict[str, object], int, float]:
        started = time.monotonic()
        with patch.object(fleet.State, "is_reset", return_value=False):
            receipt, code = client.observe(KEY, True, timeout)
        return receipt, code, time.monotonic() - started

    def test_wait_stops_contacting_the_provider_without_a_named_end(self) -> None:
        base = serve(self, BUSY, self.calls)
        with patch.object(api, "BASE_URL", base):
            receipt, code, elapsed = self.observe(4)
        self.assertEqual((code, receipt["observation"], receipt["state"]), (75, "unreachable", "RUNNING"))
        self.assertEqual(self.calls, ["GET", "POST"])
        self.assertLess(elapsed, 2)

    def test_wait_retries_once_at_a_retry_after_inside_the_window(self) -> None:
        base = serve(self, BUSY, self.calls, retry_after="1")
        with patch.object(api, "BASE_URL", base):
            receipt, code, elapsed = self.observe(4)
        self.assertEqual((code, receipt["observation"]), (75, "unreachable"))
        self.assertEqual(self.calls, ["GET", "POST", "GET", "POST"])
        self.assertGreaterEqual(elapsed, 0.9)
        self.assertLess(elapsed, 3)

    def test_task_fetch_names_the_lockout_and_exits_75(self) -> None:
        base = serve(self, BUSY, self.calls)
        error = io.StringIO()
        with patch.object(api, "BASE_URL", base), patch.object(fleet.State, "is_reset", return_value=False), \
                contextlib.redirect_stderr(error):
            self.assertEqual(download.fetch(KEY, str(self.root / "dest")), 75)
        self.assertIn("Provider refused the connection (busy: machine is busy)", error.getvalue())
        self.assertNotIn("require an observed", error.getvalue())


if __name__ == "__main__":
    unittest.main()
