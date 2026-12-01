# Private callback descriptors and bounded result-transfer envelopes.
# Shared by snapshot creation, the remote sender and the authenticated local receiver.
import base64
import json
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from rbox.config import state_dir
from rbox.tasks.files import durable_write
from rbox.tasks.model import COMPLETED, integer, object_json, text

CHUNK = 64 * 1024
MAX_REQUEST = 128 * 1024


def endpoint(value: str) -> str:
    parsed = urlsplit(value)
    private = (parsed.scheme == "https" and parsed.hostname is not None
               and parsed.hostname.endswith(".ts.net"))
    loopback = parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")
    if not (private or loopback) or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Result endpoint must be tailnet HTTPS or loopback HTTP")
    if parsed.path != "/rbox-results" or parsed.port is None:
        raise ValueError("Invalid result endpoint path or port")
    return value


@dataclass(frozen=True)
class Callback:
    url: str
    secret: str

    @classmethod
    def read(cls, path: Path) -> "Callback":
        if path.is_symlink():
            raise ValueError("Callback descriptor must not be a symlink")
        raw = object_json(path.read_bytes())
        secret = text(raw, "secret")
        if not re.fullmatch(r"[a-f0-9]{64}", secret):
            raise ValueError("Invalid callback capability")
        return cls(endpoint(text(raw, "url")), secret)


def freeze(target: Path) -> Path | None:
    settings = state_dir() / "results/endpoint.json"
    if not settings.exists():
        return None
    url = endpoint(text(object_json(settings.read_bytes()), "url"))
    path = target / "callback.json"
    durable_write(path, json.dumps({"url": url, "secret": secrets.token_hex(32)}).encode())
    return path


@dataclass(frozen=True)
class Envelope:
    receipt: dict[str, object]
    size: int
    digest: str
    offset: int
    data: bytes
    complete: bool

    @classmethod
    def decode(cls, encoded: bytes) -> "Envelope":
        if len(encoded) > MAX_REQUEST:
            raise ValueError("Result request exceeds size limit")
        raw = object_json(encoded)
        receipt = raw.get("receipt")
        if not isinstance(receipt, dict):
            raise ValueError("Missing original result receipt")
        size, offset = integer(raw, "log_size"), integer(raw, "offset")
        digest = text(raw, "log_hash")
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or type(raw.get("complete")) is not bool:
            raise ValueError("Invalid result manifest")
        data = base64.b64decode(text(raw, "log"), validate=True)
        complete = raw["complete"] is True
        if len(data) > CHUNK or offset + len(data) > size or (complete and offset + len(data) != size):
            raise ValueError("Invalid result log chunk")
        return cls(object_json(json.dumps(receipt)), size, digest, offset, data, complete)


def encode(manifest: dict[str, object], offset: int, data: bytes) -> bytes:
    size = integer(manifest, "log_size")
    return json.dumps({**manifest, "offset": offset, "log": base64.b64encode(data).decode(),
                       "complete": offset + len(data) == size}, allow_nan=False).encode()
