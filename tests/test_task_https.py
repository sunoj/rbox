# Hermetic completion HTTPS routing tests with mocked sockets and a synthetic peer map.
# Reproduces fake-IP DNS interception while preserving the original TLS server name.
import io
import json
import socket
import ssl
import sys
import unittest
from unittest.mock import Mock, patch

from rbox import runner
from rbox.results import https, outbox, protocol

HOST = "node.example.ts.net"
PEER = "100.64.0.9"


class HttpsTests(unittest.TestCase):
    def peer_map(self, **changes: object) -> bytes:
        value: dict[str, object] = {"BackendState": "Running", "Peer": {
            "fixture": {"DNSName": HOST + ".", "TailscaleIPs": [PEER]}}}
        value.update(changes)
        return json.dumps(value).encode()

    def test_missing_stopped_or_ambiguous_peer_map_never_falls_back_to_system_dns(self) -> None:
        duplicate = {str(index): {"DNSName": HOST, "TailscaleIPs": [PEER]} for index in range(2)}
        for value in (self.peer_map(BackendState="Stopped"), self.peer_map(Peer={}),
                      self.peer_map(Peer=duplicate)):
            with patch.object(runner, "run", return_value=runner.Result(0, value)), \
                    self.assertRaises(ValueError):
                https.addresses(HOST)

    def test_receiver_addresses_must_be_owned_by_the_tailnet(self) -> None:
        value = self.peer_map(Peer={"fixture": {"DNSName": HOST, "TailscaleIPs": ["198.18.0.9"]}})
        with patch.object(runner, "run", return_value=runner.Result(0, value)), \
                self.assertRaisesRegex(ValueError, "outside the tailnet"):
            https.addresses(HOST)

    def test_userspace_transport_uses_nc_and_reaps_on_close(self) -> None:
        context = Mock()
        context.wrap_socket.side_effect = lambda sock, **kwargs: sock
        connection = https.Connection(HOST, 9443, timeout=0.2, context=context)
        start = runner.stream
        children = []

        def echo(argv: list[str], transport: socket.socket) -> object:
            self.assertEqual(argv, ["tailscale", "nc", PEER, "9443"])
            child = start([sys.executable, "-c",
                           "import os; os.write(1, os.read(0, 4))"], transport)
            children.append(child)
            return child

        with patch.object(runner, "run", return_value=runner.Result(0, self.peer_map(TUN=False))) as run, \
                patch.object(runner, "stream", side_effect=echo), \
                patch("socket.create_connection") as plain:
            try:
                connection.connect()
                connection.sock.sendall(b"ping")
                self.assertEqual(connection.sock.recv(4), b"ping")
                self.assertEqual(connection.sock.gettimeout(), 0.2)
                context.wrap_socket.assert_called_once_with(connection.sock, server_hostname=HOST)
            finally:
                connection.close()
            connection.close()
        plain.assert_not_called()
        run.assert_called_once_with(["tailscale", "status", "--json"], timeout=10)
        self.assertIsNotNone(children[0].returncode)

    def test_tun_true_keeps_plain_socket_transport(self) -> None:
        context = Mock()
        connection = https.Connection(HOST, 9443, timeout=2, context=context)
        with patch.object(runner, "run", return_value=runner.Result(0, self.peer_map(TUN=True))), \
                patch.object(runner, "stream") as stream, \
                patch("socket.create_connection") as plain:
            connection.connect()
            plain.assert_called_once_with((PEER, 9443), 2, None)
            context.wrap_socket.assert_called_once_with(plain.return_value, server_hostname=HOST)
            stream.assert_not_called()
            connection.close()

    def test_userspace_child_reaped_on_handshake_failure_and_timeout(self) -> None:
        for failure in (ssl.SSLError("fixture handshake failure"), TimeoutError("fixture timeout")):
            with self.subTest(failure=failure):
                context = Mock()
                context.wrap_socket.side_effect = failure
                connection = https.Connection(HOST, timeout=0.1, context=context)
                start = runner.stream
                children = []

                def waiting(argv: list[str], transport: socket.socket) -> object:
                    child = start([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"], transport)
                    children.append(child)
                    return child

                with patch.object(runner, "run", return_value=runner.Result(0, self.peer_map(TUN=False))), \
                        patch.object(runner, "stream", side_effect=waiting), \
                        self.assertRaises(type(failure)):
                    connection.connect()
                self.assertIsNotNone(children[0].returncode)
                self.assertIsNone(connection._child)

    def test_userspace_timeout_reaps_child_before_trying_next_address(self) -> None:
        context = Mock()
        calls = []

        def handshake(sock: socket.socket, **kwargs: object) -> socket.socket:
            calls.append(sock)
            if len(calls) == 1:
                sock.recv(1)
            return sock

        context.wrap_socket.side_effect = handshake
        connection = https.Connection(HOST, timeout=0.02, context=context)
        children = []
        start = runner.stream

        def waiting(argv: list[str], transport: socket.socket) -> object:
            if children:
                self.assertIsNotNone(children[-1].returncode)
            child = start([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"], transport)
            children.append(child)
            return child

        peers = {"fixture": {"DNSName": HOST, "TailscaleIPs": [PEER, "100.64.0.10"]}}
        status = runner.Result(0, self.peer_map(TUN=False, Peer=peers))
        with patch.object(runner, "run", return_value=status), \
                patch.object(runner, "stream", side_effect=waiting):
            try:
                connection.connect()
                self.assertEqual(len(children), 2)
            finally:
                connection.close()
        self.assertTrue(all(child.returncode is not None for child in children))

    def test_userspace_spawn_failure_closes_both_sockets(self) -> None:
        pair = socket.socketpair()
        connection = https.Connection(HOST, timeout=0.1)
        with patch("socket.socketpair", return_value=pair), \
                patch.object(runner, "stream", side_effect=OSError("fixture spawn failure")), \
                self.assertRaises(OSError):
            connection.nc_socket(PEER)
        self.assertEqual([sock.fileno() for sock in pair], [-1, -1])

    def test_response_owns_child_while_connection_close_body_is_streaming(self) -> None:
        context = Mock()
        context.wrap_socket.side_effect = lambda sock, **kwargs: sock
        connection = https.Connection(HOST, timeout=1, context=context)
        start = runner.stream
        children = []
        script = ("import os, time; os.read(0, 4096); "
                  "os.write(1, b'HTTP/1.1 200 OK\\r\\nConnection: close\\r\\n"
                  "Content-Length: 4\\r\\n\\r\\n'); time.sleep(0.05); os.write(1, b'pong'); "
                  "os.read(0, 1)")

        def respond(argv: list[str], transport: socket.socket) -> object:
            child = start([sys.executable, "-c", script], transport)
            children.append(child)
            return child

        with patch.object(runner, "run", return_value=runner.Result(0, self.peer_map(TUN=False))), \
                patch.object(runner, "stream", side_effect=respond):
            try:
                connection.request("GET", "/")
                with connection.getresponse() as response:
                    self.assertIsNone(connection.sock)
                    self.assertIsNone(children[0].returncode)
                    self.assertEqual(response.read(), b"pong")
                self.assertIsNotNone(children[0].returncode)
            finally:
                connection.close()

    def test_result_request_uses_tailnet_peer_instead_of_intercepted_dns(self) -> None:
        peer_map = {"BackendState": "Running", "Peer": {
            "fixture": {"DNSName": HOST + ".", "TailscaleIPs": [PEER]}}}
        reply = b'{"id":"fixture"}'
        wire = b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(reply)).encode() + b"\r\n\r\n" + reply
        connection = Mock(spec=socket.socket)
        connection.makefile.return_value = io.BytesIO(wire)

        def connect(address: tuple[str, int]) -> None:
            if address[0] != PEER:
                raise TimeoutError("Synthetic intercepted DNS destination")

        def resolve(host: str, port: int, *args: object,
                    **kwargs: object) -> list[tuple[int, int, int, str, tuple[str, int]]]:
            address = "198.18.0.9" if host == HOST else host
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port))]

        connection.connect.side_effect = connect
        context = Mock()
        context.wrap_socket.return_value = connection
        with patch("socket.socket", return_value=connection), \
                patch("socket.getaddrinfo", side_effect=resolve), \
                patch("ssl._create_default_https_context", return_value=context), \
                patch.object(runner, "run", return_value=runner.Result(0, json.dumps(peer_map).encode())):
            receipt = outbox.request(protocol.Callback(f"https://{HOST}:9443/rbox-results", "0" * 64),
                                     "a" * 32, b"fixture")
        self.assertEqual(receipt, {"id": "fixture"})
        context.wrap_socket.assert_called_once_with(connection, server_hostname=HOST)
        connection.connect.assert_called_once_with((PEER, 9443))


if __name__ == "__main__":
    unittest.main()
