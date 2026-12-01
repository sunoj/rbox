# Resolve configured prefixes from validated Tailscale status data.
# Exports Peer, unusable, resolve, status; depends on the shared runner and the peer cache.
import json
import re
from dataclasses import dataclass, field
from datetime import datetime

from rbox import runner


@dataclass(frozen=True)
class Peer:
    identity: tuple[str, str]
    hostname: str
    dns: str
    ip: str
    online: bool
    created: datetime
    # A box with Tailscale SSH disabled advertises no host keys; `tailscale ssh` then fails
    # strict host-key checking, so the box cannot be reached however many times we retry.
    tailscale_ssh: bool = True
    path: str = ""
    # "tailscale" peers come from the tailnet; "instabox" peers from the vendor API gateway.
    via: str = "tailscale"
    # Advertised SSH host keys; a cached peer is reached by OpenSSH pinned to exactly these.
    host_keys: tuple[str, ...] = field(default=(), compare=False)
    # Seconds since the live status this peer came from; None for a live `tailscale status`.
    cache_age: float | None = field(default=None, compare=False)


def host_key(text: str) -> bool:
    return re.fullmatch(r"(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) [A-Za-z0-9+/]+={0,3}",
                        text) is not None


def unusable(peer: Peer) -> str | None:
    if not peer.online:
        return "offline"
    if not peer.tailscale_ssh:
        return "Tailscale SSH disabled (no SSH host keys advertised); on the box run: tailscale set --ssh"
    return None


def policy_denied(error: object) -> bool:
    return "tailnet policy does not permit" in str(error).lower()


def parse_peer(raw: object) -> Peer:
    if not isinstance(raw, dict):
        raise ValueError("Invalid Tailscale peer")
    fields = ("ID", "PublicKey", "HostName", "DNSName", "Created")
    if not all(isinstance(raw.get(key), str) and raw[key] for key in fields):
        raise ValueError("Tailscale peer is missing identity or DNS fields")
    dns = raw["DNSName"].rstrip(".")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", dns):
        raise ValueError("Invalid Tailscale DNS name")
    keys = raw.get("sshHostKeys") or []
    if not isinstance(keys, list):
        raise ValueError("Invalid Tailscale SSH host keys")
    ips = raw.get("TailscaleIPs", [])
    if not isinstance(ips, list) or not all(isinstance(ip, str) for ip in ips):
        raise ValueError("Invalid Tailscale IP list")
    return Peer((raw["ID"], raw["PublicKey"]), raw["HostName"], dns,
                ips[0] if ips else "-", raw.get("Online") is True,
                datetime.fromisoformat(raw["Created"].replace("Z", "+00:00")),
                bool(keys), peer_path(raw),
                host_keys=tuple(key for key in keys if isinstance(key, str) and host_key(key)))


def peer_path(raw: dict[str, object]) -> str:
    if raw.get("CurAddr"):
        return "direct"
    relay = raw.get("Relay")
    return f"relay (DERP {relay})" if isinstance(relay, str) and relay.isalnum() else ""


def status(timeout: float = runner.DEFAULT_TIMEOUT) -> list[Peer]:
    from rbox import peer_cache
    result = runner.run(["tailscale", "status", "--json"], timeout=timeout).check()
    try:
        raw = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        # An empty or non-JSON body is a CLI that could not reach its daemon, not a peer map.
        # Only the sandbox failure (exit 0; a missing daemon exits nonzero) may use the cache.
        output = (result.stdout + result.stderr).decode(errors="replace")
        reason = f"tailscale status returned no JSON ({error.msg} at byte {error.pos})"
        if not peer_cache.sandboxed(output):
            raise ValueError(reason) from error
        if peer_cache.command not in peer_cache.COMMANDS:
            raise peer_cache.Refused() from error
        reason += f": {output.strip().splitlines()[0]}"
        try:
            return peer_cache.load(reason)
        except (OSError, ValueError) as cache_error:
            raise ValueError(f"{reason}; peer cache unavailable: {cache_error}") from error
    if not isinstance(raw, dict) or not isinstance(raw.get("Peer"), dict):
        raise ValueError("Tailscale status has no peer map")
    # A stopped backend still serves its cached peer map with Online flags; refuse it.
    state = raw.get("BackendState")
    if state != "Running":
        detail = "BackendState missing" if "BackendState" not in raw else f"BackendState {state!s}"
        raise ValueError(f"Tailscale is not running ({detail}); run: tailscale up")
    peers = [parse_peer(peer) for peer in raw["Peer"].values()]
    peer_cache.save(peers)
    return peers


def resolve(name: str, peers: list[Peer]) -> tuple[Peer, list[Peer]]:
    matches = [p for p in peers if re.fullmatch(re.escape(name) + r"(?:-\d+)?", p.hostname)]
    if not matches:
        raise ValueError(f"{name}: no matching Tailscale peer")
    matches.sort(key=lambda p: (p.online, p.created, p.dns), reverse=True)
    return matches[0], matches[1:]
