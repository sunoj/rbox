# Stable-name cleanup and read-only stale counts for configured boxes.
# Exports prune, stale_devices and inventory; depends on config, resolver and API.
import sys

from rbox.config import Box, load_tailscale
from rbox.resolver import Peer, resolve, status
from .api import ApiError, Client, Device


def inventory() -> tuple[Client, list[Device]]:
    credentials = load_tailscale()
    if credentials is None:
        raise ValueError("no tailscale credentials configured")
    client = Client(credentials)
    return client, client.devices()


def stale_devices(name: str, peer: Peer, devices: list[Device]) -> list[Device]:
    return [device for device in devices
            if device.hostname == name and device.node_id != peer.identity[0]]


def check_live(box: Box, peers: list[Peer]) -> None:
    cached = next((peer for peer in peers if peer.cache_age is not None), None)
    if cached is not None:
        from rbox.peer_cache import refuse
        raise refuse(box.name, cached, "device cleanup or rename")


def check_automatic(box: Box, peers: list[Peer], devices: list[Device]) -> None:
    check_live(box, peers)
    peer, stale = resolve(box.name, peers)
    online = {p.identity[0] for p in peers if p.online}
    if sum(p.online for p in [peer, *stale]) > 1 or any(
        device.node_id in online for device in stale_devices(box.name, peer, devices)
    ):
        raise RuntimeError(f"{box.name}: automatic ensure/prune refused: live devices are ambiguous; "
                           f"manual rbox ensure {box.name} needed")


def automatic_safe(box: Box, peers: list[Peer]) -> None:
    if box.non_tailnet:
        return
    # Inventory is read-only; refuse before bootstrap or any device mutation.
    check_automatic(box, peers, [])
    if load_tailscale() is not None:
        check_automatic(box, peers, inventory()[1])


def prune_box(box: Box, peer: Peer, client: Client, devices: list[Device],
              dry_run: bool, *, automatic: bool = False) -> None:
    live = [device for device in devices if device.node_id == peer.identity[0]]
    if len(live) != 1:
        print(f"rbox: {box.name} skipped: live device missing or ambiguous in API inventory")
        return
    for old in stale_devices(box.name, peer, devices):
        if not dry_run:
            if automatic:
                verify_peer(box, peer, status(), devices)
            client.delete(old.id)
        verb = "would delete" if dry_run else "deleted"
        print(f"rbox: {box.name} {verb} stale device {old.id} (last seen {old.last_seen[:10]})")
    label = live[0].name.split(".", 1)[0]
    if label != box.name:
        if not dry_run:
            if automatic:
                verify_peer(box, peer, status(), devices)
            client.rename(live[0].id, box.name)
        verb = "would rename" if dry_run else "renamed"
        print(f"rbox: {box.name} {verb} {label} -> {box.name}")


def verify_peer(box: Box, peer: Peer, peers: list[Peer], devices: list[Device]) -> None:
    check_automatic(box, peers, devices)
    selected, _ = resolve(box.name, peers)
    if selected.identity != peer.identity:
        raise RuntimeError(f"{box.name}: peer changed; manual rbox ensure {box.name} needed")


def prune(boxes: list[Box], dry_run: bool = False, *, peers: list[Peer] | None = None,
          automatic: bool = False) -> int:
    boxes = [box for box in boxes if not box.non_tailnet]
    if not boxes:
        return 0
    client, devices = inventory()
    peers = status() if peers is None else peers
    failed = False
    for box in boxes:
        check_live(box, peers)
        try:
            peer, _ = resolve(box.name, peers)
        except ValueError:
            print(f"rbox: {box.name} skipped: no matching Tailscale peer")
            continue
        try:
            if automatic:
                verify_peer(box, peer, status(), devices)
                prune_box(box, peer, client, devices, dry_run, automatic=True)
            else:
                prune_box(box, peer, client, devices, dry_run)
        except ApiError as error:
            print(f"rbox: {box.name}: {error}", file=sys.stderr)
            failed = True
    return int(failed)
