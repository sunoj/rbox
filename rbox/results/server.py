# Loopback-only, bounded HTTP completion receiver for a private tailnet reverse proxy.
# Logs no request headers, capabilities, command arguments or result bodies.
from __future__ import annotations

import json
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore
from typing import cast

from rbox.config import state_dir
from rbox.results.inbox import Inbox, Unauthorized
from rbox.results.protocol import MAX_REQUEST


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], tasks: Path) -> None:
        self.inbox = Inbox(tasks)
        self.slots = BoundedSemaphore(32)
        super().__init__(address, Handler)

    def process_request(self, request: socket.socket, address: tuple[str, int]) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request: socket.socket, address: tuple[str, int]) -> None:
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        self.request.settimeout(10)
        super().setup()

    def log_message(self, format: str, *args: object) -> None:
        pass

    def reply(self, code: int, value: dict[str, object]) -> None:
        data = json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def receipt(self, value: dict[str, object]) -> None:
        self.reply(200, value)

    def do_GET(self) -> None:
        if self.path == "/health":
            self.reply(200, {"service": "rbox-results", "ready": True})
        else:
            self.reply(404, {"error": "unknown route"})

    def do_POST(self) -> None:
        try:
            if not self.path.startswith("/rbox-results/"):
                self.reply(404, {"error": "unknown route"})
                return
            inbox = cast(Server, self.server).inbox
            record = inbox.authenticate(self.path.removeprefix("/rbox-results/"),
                                        self.headers.get("Authorization", ""))
            if self.headers.get("Transfer-Encoding"):
                raise ValueError("Chunked request framing is unsupported")
            size = int(self.headers.get("Content-Length", "0"))
            if size <= 0 or size > MAX_REQUEST:
                self.reply(413, {"error": "invalid request size"})
                return
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError("Incomplete result request")
            self.receipt(inbox.accept(record, data))
        except Unauthorized:
            self.reply(401, {"error": "invalid capability"})
        except (ValueError, OSError):
            self.reply(409, {"error": "result rejected"})
        except Exception:
            self.reply(503, {"error": "result persistence unavailable"})


def serve(port: int) -> None:
    if not 1 <= port <= 65535:
        raise ValueError("Invalid receiver port")
    with Server(("127.0.0.1", port), state_dir() / "tasks") as receiver:
        receiver.serve_forever()
