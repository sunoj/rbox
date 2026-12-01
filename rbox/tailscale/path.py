# Optional path diagnostics for one authenticated peer from Tailscale's local status.
# Exports transport; shells out through runner and never exposes peer addresses or keys.
import json

from rbox import runner


def transport(identity: tuple[str, str]) -> str:
    try:
        result = runner.run(["tailscale", "status", "--json"], timeout=5).check()
        raw = json.loads(result.stdout)
        if not isinstance(raw, dict) or not isinstance(raw.get("Peer"), dict):
            return ""
        for peer in raw["Peer"].values():
            if not isinstance(peer, dict) or (peer.get("ID"), peer.get("PublicKey")) != identity:
                continue
            from rbox.resolver import peer_path
            return peer_path(peer)
    except (OSError, RuntimeError, ValueError):
        pass
    return ""
