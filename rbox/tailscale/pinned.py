# OpenSSH to a cached peer's tailnet address, pinned to the host keys Tailscale advertised live.
# Exports argv; used when the Tailscale CLI is unusable, so `tailscale ssh` cannot run either.
import atexit
import os
import tempfile
from pathlib import Path

from rbox.resolver import Peer

_FILES: dict[tuple[str, tuple[str, ...]], str] = {}


def known_hosts(peer: Peer) -> str:
    """A private, process-lifetime known_hosts file; the state dir may be read-only in a sandbox."""
    key = (peer.dns, peer.host_keys)
    if key not in _FILES:
        fd, name = tempfile.mkstemp(prefix="rbox-known-hosts-")
        with os.fdopen(fd, "w") as stream:
            stream.writelines(f"{peer.dns} {host_key}\n" for host_key in peer.host_keys)
        atexit.register(Path(name).unlink, missing_ok=True)
        _FILES[key] = name
    return _FILES[key]


def argv(name: str, user: str, peer: Peer, connect_timeout: int) -> list[str]:
    if not peer.host_keys:
        raise RuntimeError(f"{name}: cached peer advertises no SSH host keys; host key cannot be verified")
    return ["ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts(peer)}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", f"HostKeyAlias={peer.dns}",
            "-o", "CheckHostIP=no", "-o", "UpdateHostKeys=no", f"{user}@{peer.ip}"]
