# Remote-only completion HTTPS tests with real TLS sockets and ephemeral certificates.
# Tests intercepted DNS routing and rejects a certificate for the wrong receiver hostname.
import hashlib
import json
import os
import platform
import socket
import ssl
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import URLError
from unittest.mock import patch

from rbox import runner
from rbox.results import https, outbox, protocol, server
from rbox.tasks.files import durable_write
from rbox.tasks.model import Spec

HOST = "node.example.ts.net"
PEER = "100.64.0.9"
KEY = "a" * 32


@unittest.skipUnless(os.environ.get("RBOX_REMOTE_E2E") == "1" and platform.system() == "Linux",
                     "TLS E2E execution requires the authorized remote Linux box")
class ResultHttps(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="rbox-result-tls-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.http = server.Server(("127.0.0.1", 0), self.root / "tasks")
        self.addCleanup(self.http.server_close)
        self.port = self.http.server_port
        self.callback = protocol.Callback(f"https://{HOST}:{self.port}/rbox-results", "0" * 64)
        spec = Spec(KEY, "box-a", "builder", "demo", "b" * 40, ("true",), (), 1, "c" * 64, 0, 1)
        self.record = self.http.inbox.database.accept(spec, "d" * 64, "LOCAL_PENDING")
        self.http.inbox.database.update(KEY, binding="original", state="RUNNING")
        descriptor = {"url": self.callback.url, "secret": self.callback.secret}
        durable_write(self.root / "tasks/objects" / KEY / "callback.json", json.dumps(descriptor).encode())
        self.record = self.http.inbox.database.observed(KEY, "FAILED", 7, "")
        self.http.inbox.database.update(KEY, state="RUNNING", command_exit=None)

    def start_tls(self, host: str) -> ssl.SSLContext:
        cert, key = self.root / "cert.pem", self.root / "key.pem"
        runner.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(key), "-out", str(cert), "-days", "1",
                    "-subj", "/CN=" + host, "-addext", "subjectAltName=DNS:" + host]).check()
        listener = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        listener.load_cert_chain(cert, key)
        self.http.socket = listener.wrap_socket(self.http.socket, server_side=True)
        thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.http.shutdown)
        return ssl.create_default_context(cafile=str(cert))

    def send(self, context: ssl.SSLContext) -> dict[str, object]:
        peer_map = {"BackendState": "Running", "Peer": {
            "fixture": {"DNSName": HOST + ".", "TailscaleIPs": [PEER]}}}
        original_connect = socket.create_connection
        original_resolve = socket.getaddrinfo

        def connect(address: tuple[str, int], *args: object, **kwargs: object) -> socket.socket:
            self.assertEqual(address, (PEER, self.port))
            return original_connect(("127.0.0.1", self.port), *args, **kwargs)

        def resolve(host: str, *args: object, **kwargs: object) -> list[tuple[object, ...]]:
            if host == HOST:
                self.fail("Result HTTPS consulted intercepted hostname DNS")
            return original_resolve(host, *args, **kwargs)

        data = b"original log\n"
        manifest = {"receipt": self.record.receipt(), "log_size": len(data),
                    "log_hash": hashlib.sha256(data).hexdigest()}
        with patch.object(runner, "run", return_value=runner.Result(0, json.dumps(peer_map).encode())), \
                patch("socket.create_connection", side_effect=connect), \
                patch("socket.getaddrinfo", side_effect=resolve), \
                patch.object(outbox, "Handler", return_value=https.Handler(context=context)):
            return outbox.request(self.callback, KEY, protocol.encode(manifest, 0, data))

    def test_intercepted_dns_does_not_prevent_verified_https_completion(self) -> None:
        receipt = self.send(self.start_tls(HOST))
        self.assertTrue(receipt["complete"])
        self.assertEqual(self.http.inbox.database.get(KEY).command_exit, 7)
        log = self.root / "tasks/objects" / KEY / "collected.log"
        self.assertEqual(log.read_bytes(), b"original log\n")

    def test_wrong_hostname_certificate_cannot_receive_a_completion_capability(self) -> None:
        with self.assertRaises(URLError) as caught:
            self.send(self.start_tls("wrong.example.ts.net"))
        self.assertIsInstance(caught.exception.reason, ssl.SSLCertVerificationError)
        self.assertEqual(self.http.inbox.database.get(KEY).state, "RUNNING")
        self.assertFalse((self.root / "tasks/objects" / KEY / "collected.log").exists())


if __name__ == "__main__":
    unittest.main()
