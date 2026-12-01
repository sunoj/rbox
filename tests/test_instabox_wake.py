# A suspended instabox machine is started once and polled to running before the certificate retry.
# A local HTTP server stands in for the API; fixture names only, no live call or user configuration.
import http.server
import json
import threading
import unittest
from unittest.mock import patch

from rbox.instabox import api, conflict

MACHINE = "m_example0000"
SUSPENDED = json.dumps({"error": {"message": "busy: machine is suspended; start it first"}}).encode()
BUSY = json.dumps({"error": "machine is busy"}).encode()
CERT = {"hostTrust": {"type": "ca", "publicKey": "ssh-ed25519 Q0FDQQ=="}, "port": 2222,
        "username": MACHINE, "certificate": "ssh-ed25519-cert-v01@openssh.com Q0VSVA==",
        "host": "gateway.example.com", "expiresAt": "2026-11-16T01:00:00Z"}


def machine(state: str) -> bytes:
    return json.dumps({"id": MACHINE, "name": "box-c", "state": state,
                       "createdAt": "2026-10-01T00:00:00Z", "guestUser": "user"}).encode()


def serve(case: unittest.TestCase, refusal: bytes, states: list[str], calls: list[str]) -> str:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            calls.append("GET")
            self.reply(200, machine(states.pop(0) if len(states) > 1 else states[0]))

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            started = "POST /start" in calls
            if self.path.endswith("/start"):
                calls.append("POST /start")
                self.reply(202, b'{"id":"op_example","state":"running"}')
            else:
                calls.append("POST /connections")
                self.reply(200, json.dumps(CERT).encode()) if started else self.reply(409, refusal)

        def reply(self, code: int, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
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


class WakeTests(unittest.TestCase):
    def test_suspended_machine_is_started_then_certified(self) -> None:
        calls: list[str] = []
        base = serve(self, SUSPENDED, ["suspended", "resuming", "running"], calls)
        with patch.object(api, "BASE_URL", base), patch.object(api, "WAKE_POLL", 0):
            cert = api.Client("ibk_example0000").certificate(MACHINE, "ssh-ed25519 Zml4dHVyZQ==")
        self.assertEqual(cert.port, 2222)
        self.assertEqual(calls, ["POST /connections", "POST /start", "GET", "GET", "GET",
                                 "POST /connections"])

    def test_plain_busy_is_not_a_start(self) -> None:
        calls: list[str] = []
        base = serve(self, BUSY, ["running"], calls)
        with patch.object(api, "BASE_URL", base), self.assertRaises(conflict.ProviderBusy):
            api.Client("ibk_example0000").certificate(MACHINE, "ssh-ed25519 Zml4dHVyZQ==")
        self.assertEqual(calls, ["POST /connections"])

    def test_start_that_never_runs_is_transient(self) -> None:
        calls: list[str] = []
        base = serve(self, SUSPENDED, ["suspended"], calls)
        with patch.object(api, "BASE_URL", base), patch.object(api, "WAKE_POLL", 0), \
                patch.object(api, "WAKE_TIMEOUT", 0.05), self.assertRaises(api.ApiError) as raised:
            api.Client("ibk_example0000").certificate(MACHINE, "ssh-ed25519 Zml4dHVyZQ==")
        self.assertTrue(raised.exception.transient)
        self.assertNotIn("ibk_", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
