# host_key = follow: a box's live SSH host keys, when one is not in the tailnet's advertisement.
# Exports live_keys; depends on runner (ssh-keyscan). The anchor is the control plane's entry for the
# resolved node plus Tailscale routing of its tailnet IP to that node; advertised keys are reported
# by the node itself, so they vouch for the path, not the node. Not limited to an unchanged identity.
import base64
import hashlib
import sys

from rbox import runner
from rbox.resolver import Peer

# Successful scans per (box, tailnet IP, advertised keys); a failed scan is retried next time.
_SCANNED: dict[tuple[str, str, tuple[str, ...]], tuple[str, ...]] = {}
SCAN_TIMEOUT = 15.0


def fingerprint(key: str) -> str:
    kind, blob = key.split()[:2]
    try:
        digest = hashlib.sha256(base64.b64decode(blob, validate=True)).digest()
    except ValueError:  # binascii.Error: an unparsable key still names its type in the notice
        return f"{kind} (unparsable)"
    return f"{kind} SHA256:{base64.b64encode(digest).decode().rstrip('=')}"


def scan(ip: str, timeout: float) -> tuple[str, ...]:
    seconds = max(1, int(min(timeout, SCAN_TIMEOUT)))
    result = runner.run(["ssh-keyscan", "-T", str(seconds), "-t", "ed25519,ecdsa,rsa", ip],
                        timeout=seconds + 2)
    lines = result.stdout.decode(errors="replace").splitlines()
    keys = {" ".join(line.split()[1:3]) for line in lines if line and not line.startswith("#")}
    return tuple(sorted(key for key in keys if len(key.split()) == 2))


def advertised(peer: Peer) -> tuple[str, ...]:
    return tuple(sorted(" ".join(key.split()[:2]) for key in peer.host_keys))


def live_keys(name: str, peer: Peer, timeout: float) -> tuple[str, ...] | None:
    """The live keys when some are not advertised. None when every live key is advertised, the
    scan gets no answer, or the address is outside the tailnet: the caller keeps `tailscale ssh`."""
    from rbox.peer_cache import tailnet
    if not tailnet(peer.ip):
        return None
    key = (name, peer.ip, advertised(peer))
    if key not in _SCANNED:
        try:
            live = scan(peer.ip, timeout)
        except (OSError, RuntimeError):
            return None
        if not live:
            return None
        _SCANNED[key] = live
        if not set(live) <= set(key[2]):
            old = ", ".join(map(fingerprint, key[2])) or "none advertised"
            new = ", ".join(map(fingerprint, live))
            print(f"{name}: SSH host key changed (host_key = follow); tailnet advertises {old}; "
                  f"following the live key {new}", file=sys.stderr)
    live = _SCANNED[key]
    return None if set(live) <= set(key[2]) else live
