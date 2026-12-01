# Bounded Tailscale OAuth and device API access through one replaceable transport.
# Exports Client, Device, ApiError and transport; depends on urllib and credentials.
import base64
import json
from dataclasses import dataclass
from http.client import HTTPException
from typing import NewType
from urllib import error, parse, request

from .credentials import Credentials

BASE_URL = "https://api.tailscale.com/api/v2"
TIMEOUT = 15
DeviceId = NewType("DeviceId", str)
NodeId = NewType("NodeId", str)


class ApiError(RuntimeError):
    pass


def transport(method: str, path: str, headers: dict[str, str],
              data: bytes | None = None) -> bytes:
    try:
        req = request.Request(BASE_URL + path, data=data, headers=headers, method=method)
        with request.urlopen(req, timeout=TIMEOUT) as response:
            return bytes(response.read())
    except error.HTTPError as failure:
        raise ApiError(f"Tailscale API {method} failed (HTTP {failure.code})") from None
    except (OSError, ValueError, HTTPException):
        # Never expose response bodies, credentials, URLs or exception details.
        raise ApiError(f"Tailscale API {method} failed") from None


def decode(data: bytes) -> dict[str, object]:
    try:
        raw = json.loads(data)
    except (ValueError, UnicodeError):
        raise ApiError("Invalid Tailscale API response") from None
    if not isinstance(raw, dict):
        raise ApiError("Invalid Tailscale API response")
    return raw


@dataclass(frozen=True)
class Device:
    id: DeviceId
    node_id: NodeId
    hostname: str
    name: str
    last_seen: str


def device(raw: object) -> Device:
    fields = ("id", "nodeId", "hostname", "name", "lastSeen")
    if not isinstance(raw, dict) or not all(
        isinstance(raw.get(key), str) and raw[key] for key in fields
    ):
        raise ApiError("Invalid Tailscale device response")
    return Device(DeviceId(raw["id"]), NodeId(raw["nodeId"]), raw["hostname"],
                  raw["name"], raw["lastSeen"])


class Client:
    def __init__(self, credentials: Credentials) -> None:
        self.tailnet = credentials.tailnet
        basic = base64.b64encode(f"{credentials.client_id}:{credentials.secret}".encode()).decode()
        raw = decode(transport("POST", "/oauth/token", {
            "Authorization": "Basic " + basic,
            "Content-Type": "application/x-www-form-urlencoded",
        }, b"grant_type=client_credentials"))
        token = raw.get("access_token")
        if not isinstance(token, str) or not token:
            raise ApiError("Tailscale OAuth response has no access token")
        self.headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}

    def devices(self) -> list[Device]:
        path = "/tailnet/" + parse.quote(self.tailnet, safe="") + "/devices"
        raw = decode(transport("GET", path, self.headers)).get("devices")
        if not isinstance(raw, list):
            raise ApiError("Invalid Tailscale devices response")
        return [device(item) for item in raw]

    def delete(self, identifier: DeviceId) -> None:
        transport("DELETE", "/device/" + parse.quote(identifier, safe=""), self.headers)

    def rename(self, identifier: DeviceId, hostname: str) -> None:
        transport("POST", "/device/" + parse.quote(identifier, safe="") + "/name",
                  self.headers, json.dumps({"name": hostname}).encode())
