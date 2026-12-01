# Bounded instabox HTTP API access: machine lookup, start of a suspended machine and SSH certificates.
# Exports Client, Machine, Certificate, ApiError, load_key and transport; a 409 becomes ProviderBusy.
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib import error, parse, request

from rbox.tailscale.credentials import secret_file

BASE_URL = "https://api.instabox.sh"
TIMEOUT = 15
CERT_TTL = 3600
RETRY_DELAYS = (1.0, 2.0)
MACHINE_ID = re.compile(r"m_[a-z0-9]{10,64}")
ONLINE = frozenset({"running", "starting", "resuming", "suspending", "suspended", "paused"})
# The provider refuses connections to a suspended machine until it is started (HTTP 409).
ASLEEP = re.compile(r"suspended|paused|stopped|start it first", re.IGNORECASE)
WAKE_TIMEOUT = 180.0
WAKE_POLL = 3.0


class ApiError(RuntimeError):
    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient


class NoRedirect(request.HTTPRedirectHandler):
    """urllib forwards custom headers on redirect; the API key must never follow one."""
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


OPENER = request.build_opener(NoRedirect)


@dataclass(frozen=True)
class Machine:
    id: str
    name: str
    state: str
    created: datetime
    guest_user: str

    @property
    def online(self) -> bool:
        return self.state in ONLINE


@dataclass(frozen=True)
class Certificate:
    host: str
    port: int
    username: str
    certificate: str = field(repr=False)
    expires: datetime
    ca_key: str


def load_key(path: Path) -> str:
    key = secret_file(path.expanduser(), "instabox", exact_mode=True)
    if not re.fullmatch(r"ibk_[A-Za-z0-9_-]{8,256}", key):
        raise ValueError("instabox API key file must contain one ibk_ key")
    return key


def transport(method: str, path: str, headers: dict[str, str], data: bytes | None = None) -> bytes:
    try:
        req = request.Request(BASE_URL + path, data=data, headers=headers, method=method)
        with OPENER.open(req, timeout=TIMEOUT) as response:
            return bytes(response.read())
    except error.HTTPError as failure:
        if failure.code == 409:
            raise conflict(method, failure) from None
        detail = " (no such machine)" if failure.code == 404 else ""
        raise ApiError(f"instabox API {method} failed (HTTP {failure.code}){detail}",
                       transient=failure.code >= 500 or failure.code == 429) from None
    except (OSError, ValueError, HTTPException):
        # Never expose response bodies, keys, certificates or exception details.
        raise ApiError(f"instabox API {method} failed", transient=True) from None


def conflict(method: str, failure: error.HTTPError) -> ApiError:
    """A 409 names a provider-side lockout; its body is bounded and sanitized by classify."""
    from rbox.instabox.conflict import BODY_LIMIT, ProviderBusy, classify
    try:
        body = failure.read(BODY_LIMIT)
    except (OSError, ValueError, HTTPException):
        body = b""
    finally:
        failure.close()
    header = failure.headers.get("Retry-After") if failure.headers else None
    step, detail, retry_at = classify(body, header)
    return ProviderBusy(method, step, detail, retry_at)


def get(path: str, headers: dict[str, str]) -> bytes:
    """A read is idempotent; a brief gateway 5xx must not end a job follow that polls every second."""
    for delay in RETRY_DELAYS:
        try:
            return transport("GET", path, headers)
        except ApiError as failure:
            if not failure.transient:
                raise
        time.sleep(delay)
    return transport("GET", path, headers)


def decode(data: bytes) -> dict[str, object]:
    try:
        raw = json.loads(data)
    except (ValueError, UnicodeError):
        raise ApiError("Invalid instabox API response") from None
    if not isinstance(raw, dict):
        raise ApiError("Invalid instabox API response")
    return raw


def text(raw: dict[str, object], key: str, pattern: str = r"[A-Za-z0-9][A-Za-z0-9_.-]*") -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ApiError(f"instabox API response has invalid {key}")
    return value


def timestamp(raw: dict[str, object], key: str) -> datetime:
    try:
        return datetime.fromisoformat(text(raw, key, r"[0-9T:.+Z-]{10,40}").replace("Z", "+00:00"))
    except ValueError:
        raise ApiError(f"instabox API response has invalid {key}") from None


def machine_path(machine: str) -> str:
    if not MACHINE_ID.fullmatch(machine):
        raise ValueError("Invalid instabox machine ID")
    return "/v1/machines/" + parse.quote(machine, safe="")


class Client:
    def __init__(self, key: str) -> None:
        self.headers = {"X-API-Key": key, "Content-Type": "application/json"}

    def machine(self, machine: str) -> Machine:
        raw = decode(get(machine_path(machine), self.headers))
        if text(raw, "id") != machine:
            raise ApiError("instabox API returned a different machine")
        return Machine(machine, text(raw, "name"), text(raw, "state", r"[a-z]+"),
                       timestamp(raw, "createdAt"), text(raw, "guestUser"))

    def certificate(self, machine: str, public_key: str, ttl: int = CERT_TTL) -> Certificate:
        try:
            return self.sign(machine, public_key, ttl)
        except ApiError as failure:
            if not asleep(failure):
                raise
        self.wake(machine)
        return self.sign(machine, public_key, ttl)

    def wake(self, machine: str) -> None:
        """Start resumes a paused machine or boots a stopped one; wait until the API reports running."""
        from rbox.instabox.conflict import ProviderBusy
        headers = {**self.headers, "Idempotency-Key": str(uuid.uuid4())}
        try:
            transport("POST", machine_path(machine) + "/start", headers, b"{}")
        except ProviderBusy as busy:
            if busy.reachability_step == "cooldown":
                raise  # A provider cooldown is reported now, not after the wake timeout.
            # Otherwise it is already starting: the state poll below decides.
        deadline = time.monotonic() + WAKE_TIMEOUT
        while self.machine(machine).state != "running":
            if time.monotonic() >= deadline:
                raise ApiError("instabox machine did not reach running after start", transient=True)
            time.sleep(WAKE_POLL)

    def sign(self, machine: str, public_key: str, ttl: int) -> Certificate:
        body = json.dumps({"publicKey": public_key, "ttlSeconds": ttl}).encode()
        headers = {**self.headers, "Idempotency-Key": str(uuid.uuid4())}
        raw = decode(transport("POST", machine_path(machine) + "/connections", headers, body))
        trust, port = raw.get("hostTrust"), raw.get("port")
        if not isinstance(trust, dict) or trust.get("type") != "ca" or type(port) is not int:
            raise ApiError("instabox certificate response has no CA host trust")
        if text(raw, "username") != machine:
            raise ApiError("instabox certificate is for a different machine")
        cert = text(raw, "certificate", r"ssh-ed25519-cert-v01@openssh\.com [A-Za-z0-9+/=]+")
        ca = text(trust, "publicKey", r"ssh-ed25519 [A-Za-z0-9+/=]+")
        host = text(raw, "host", r"[a-z0-9][a-z0-9.-]*\.[a-z]+")
        return Certificate(host, port, machine, cert, timestamp(raw, "expiresAt"), ca)


def asleep(failure: ApiError) -> bool:
    from rbox.instabox.conflict import ProviderBusy
    return (isinstance(failure, ProviderBusy) and failure.reachability_step == "busy"
            and bool(ASLEEP.search(failure.detail)))
