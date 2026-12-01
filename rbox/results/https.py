# Route completion HTTPS through the authenticated local Tailscale peer map.
# Avoids intercepted system DNS while retaining the original TLS hostname and certificate checks.
import ipaddress
import socket
from subprocess import Popen
from http.client import HTTPResponse, HTTPSConnection
from urllib.request import HTTPSHandler, Request

from rbox import runner
from rbox.tasks.model import object_json

NETWORKS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def addresses(host: str) -> tuple[str, ...]:
    return route(host)[0]


def route(host: str) -> tuple[tuple[str, ...], bool]:
    value = object_json(runner.run(["tailscale", "status", "--json"], timeout=10).check().stdout)
    peers = value.get("Peer")
    if value.get("BackendState") != "Running" or not isinstance(peers, dict):
        raise ValueError("Result delivery requires a running Tailscale peer map")
    nodes = [value.get("Self"), *peers.values()]
    matches = [node for node in nodes if isinstance(node, dict)
               and isinstance(node.get("DNSName"), str)
               and str(node["DNSName"]).rstrip(".").lower() == host.lower()]
    if len(matches) != 1:
        raise ValueError("Result receiver is not uniquely identified in the tailnet")
    raw = matches[0].get("TailscaleIPs")
    if not isinstance(raw, list) or not raw or not all(isinstance(item, str) for item in raw):
        raise ValueError("Result receiver has no valid tailnet addresses")
    result: list[str] = []
    for item in raw:
        address = ipaddress.ip_address(str(item))
        if not any(address in network for network in NETWORKS):
            raise ValueError("Result receiver address is outside the tailnet")
        result.append(str(address))
    return tuple(result), value.get("TUN") is False


class Response(HTTPResponse):
    child: Popen[bytes] | None = None

    def close(self) -> None:
        try:
            super().close()
        finally:
            if self.child is not None:
                child, self.child = self.child, None
                runner.stop([child])


class Connection(HTTPSConnection):
    _child: Popen[bytes] | None = None

    def response_class(self, sock: socket.socket, debuglevel: int = 0,
                       method: str | None = None, url: str | None = None) -> HTTPResponse:
        response = Response(sock, debuglevel, method=method, url=url)
        response.child, self._child = self._child, None
        return response

    def nc_socket(self, address: str) -> socket.socket:
        plain, child = socket.socketpair()
        try:
            timeout = (socket.getdefaulttimeout() if self.timeout is socket._GLOBAL_DEFAULT_TIMEOUT
                       else self.timeout)
            plain.settimeout(timeout)
            self._child = runner.stream(["tailscale", "nc", address, str(self.port)], child)
            return plain
        except BaseException:
            plain.close()
            raise
        finally:
            child.close()

    def close(self) -> None:
        try:
            super().close()
        finally:
            if self._child is not None:
                child, self._child = self._child, None
                runner.stop([child])

    def connect(self) -> None:
        if self._tunnel_host:
            raise ValueError("Result HTTPS does not use proxy tunnels")
        last: OSError | None = None
        targets, userspace = route(self.host)
        for address in targets:
            plain: socket.socket | None = None
            try:
                plain = (self.nc_socket(address) if userspace else socket.create_connection(
                    (address, self.port), self.timeout, self.source_address))
                self.sock = self._context.wrap_socket(plain, server_hostname=self.host)
                return
            except BaseException as error:
                if plain is not None:
                    plain.close()
                self.close()
                if not isinstance(error, OSError):
                    raise
                last = error
        raise last or OSError("Result receiver has no reachable tailnet address")


class Handler(HTTPSHandler):
    def https_open(self, request: Request) -> HTTPResponse:
        return self.do_open(Connection, request, context=self._context)
