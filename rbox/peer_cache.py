# Last live, Running Tailscale peer map for CLIs that cannot reach their daemon (agent sandboxes).
# Exports MAX_AGE, COMMANDS, Refused, sandboxed, path, save, load and refuse. Only COMMANDS may use
# cached peers; they carry their age and are never liveness, identity or reset evidence: they only
# name an address whose pinned host keys OpenSSH then checks.
import ipaddress
import json
import math
import os
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from rbox.config import state_dir
from rbox.resolver import Peer, host_key

if TYPE_CHECKING:
    from rbox.remote import Remote

MAX_AGE = 6 * 3600.0
VERSION = 1
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
PATH = re.compile(r"(|direct|relay \(DERP [A-Za-z0-9]+\))")
# What the standalone app's CLI prints, with exit 0, when a seatbelt sandbox blocks its daemon.
SANDBOX = ("failed to start", "Failed to load preferences")
_ANNOUNCED: set[str] = set()


# The durable task workflow plus read-only views. Legacy job commands (run, exec, wait, log, ...)
# feed failures into box-loss recovery, so they never see cached data.
COMMANDS = frozenset(("status", "list", "pick", "ensure", "submit", "resume", "task", "task-log",
                      "task-fetch"))
command = ""  # The running CLI action; set once by rbox.cli.


class Refused(Exception):
    """Not an OSError/ValueError/RuntimeError, so no transport or recovery handler catches it."""

    def __init__(self) -> None:
        super().__init__(f"{command or 'this command'} needs a live Tailscale peer map; "
                         "inside a sandbox use rbox submit/resume")


def sandboxed(output: str) -> bool:
    return any(marker in output for marker in SANDBOX)


def tailnet(ip: str) -> bool:
    try:
        return any(ipaddress.ip_address(ip) in network for network in TAILNET)
    except ValueError:
        return False


def path() -> Path:
    return state_dir() / "peers.json"


def encode(peer: Peer) -> dict[str, object]:
    return {"ID": peer.identity[0], "PublicKey": peer.identity[1], "HostName": peer.hostname,
            "DNSName": peer.dns, "IP": peer.ip, "Online": peer.online,
            "Created": peer.created.isoformat(), "TailscaleSSH": peer.tailscale_ssh,
            "HostKeys": list(peer.host_keys), "Path": peer.path}


def save(peers: list[Peer]) -> None:
    """Called only with peers parsed from a live, Running `tailscale status`."""
    target = path()
    document = {"version": VERSION, "BackendState": "Running", "saved_at": time.time(),
                "peers": [encode(peer) for peer in peers if tailnet(peer.ip)]}
    temporary: str | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".peers-")
        with os.fdopen(fd, "w") as stream:
            json.dump(document, stream)
        os.replace(temporary, target)
        temporary = None
    except OSError:
        pass  # A read-only state dir must not break live discovery.
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def text(raw: dict[str, object], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"cached peer has no {key}")
    return value


def decode(raw: object, age: float) -> Peer:
    if not isinstance(raw, dict):
        raise ValueError("invalid cached peer")
    dns, ip = text(raw, "DNSName"), text(raw, "IP")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", dns):
        raise ValueError("invalid cached DNS name")
    if not tailnet(ip):
        raise ValueError("cached peer address is outside the tailnet")
    keys, route = raw.get("HostKeys"), raw.get("Path")
    if not isinstance(keys, list) or not all(isinstance(key, str) and host_key(key) for key in keys):
        raise ValueError("invalid cached host keys")
    if not isinstance(route, str) or not PATH.fullmatch(route):
        raise ValueError("invalid cached path")
    if type(raw.get("Online")) is not bool or type(raw.get("TailscaleSSH")) is not bool:
        raise ValueError("invalid cached peer flags")
    return Peer((text(raw, "ID"), text(raw, "PublicKey")), text(raw, "HostName"), dns, ip,
                raw["Online"], datetime.fromisoformat(text(raw, "Created")), raw["TailscaleSSH"],
                route, host_keys=tuple(keys), cache_age=age)


def load(reason: str) -> list[Peer]:
    """Peers saved by the last live run, refused when stale, future-dated or not Running."""
    raw = json.loads(path().read_text())
    if not isinstance(raw, dict) or raw.get("version") != VERSION:
        raise ValueError("unrecognized peer cache")
    if raw.get("BackendState") != "Running":
        raise ValueError("cached BackendState is not Running")
    saved = raw.get("saved_at")
    if type(saved) not in (int, float) or not math.isfinite(saved):
        raise ValueError("invalid peer cache timestamp")
    age = time.time() - saved
    if not 0 <= age <= MAX_AGE:
        raise ValueError(f"peer cache is stale or future-dated (age {age:.0f}s, bound {MAX_AGE:.0f}s)")
    if not isinstance(raw.get("peers"), list):
        raise ValueError("invalid cached peer map")
    peers = [decode(peer, round(age, 1)) for peer in raw["peers"]]
    if reason not in _ANNOUNCED:  # Fleet commands read status once per box; say it once.
        _ANNOUNCED.add(reason)
        print(f"rbox: peer map from cache, age {age:.0f}s ({reason})", file=sys.stderr)
    return peers


def ensure_noop(remote: "Remote", current: bool) -> bool:
    """A cached peer may confirm a current stamp, but never bootstrap or record a stamp."""
    peer = remote.peer
    if peer is None or peer.cache_age is None:
        return False
    if not current:
        raise refuse(remote.box.name, peer, "bootstrap and stamp write")
    print(f"{remote.box.name}: already ensured (no-op; peer map from cache, age {peer.cache_age:.0f}s; "
          "local state not updated)")
    return True


def refuse(name: str, peer: Peer, action: str) -> RuntimeError:
    return RuntimeError(f"{name}: {action} refused: peer map from cache (age {peer.cache_age:.0f}s); "
                        "identity, reset and stamp decisions need a live `tailscale status`")
