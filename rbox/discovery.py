# Provider-aware discovery without coupling independent control planes.
# Keeps Tailscale resolution injectable and provider credentials local.
from collections.abc import Callable
from typing import TYPE_CHECKING

from rbox.config import Box, load_instabox
from rbox.instabox import api, transport
from rbox.resolver import Peer


if TYPE_CHECKING:
    from rbox.tailscale.api import Device


def client() -> api.Client:
    return api.Client(api.load_key(load_instabox()))


def status(boxes: list[Box], tailscale: Callable[[], list[Peer]]) -> list[Peer]:
    return fleet_status(boxes, tailscale)[0]


def fleet_status(boxes: list[Box], tailscale: Callable[[], list[Peer]]
                 ) -> tuple[list[Peer], BaseException | None]:
    """Raise a Tailscale failure only when no non-tailnet box can still be reported."""
    peers, failure = checked_status(boxes, tailscale)
    if failure is not None and not any(box.non_tailnet for box in boxes):
        raise failure
    return peers, failure


def checked_status(boxes: list[Box], tailscale: Callable[[], list[Peer]]
                   ) -> tuple[list[Peer], BaseException | None]:
    """Tailscale peers plus the discovery failure, which fleet views report per Tailscale box."""
    if not any(box.via == "tailscale" for box in boxes):
        return [], None
    try:
        return tailscale(), None
    except (OSError, ValueError, RuntimeError) as error:
        return [], error


def resolve(box: Box, peers: list[Peer],
            tailscale: Callable[[str, list[Peer]], tuple[Peer, list[Peer]]]) -> tuple[Peer, list[Peer]]:
    if box.via == "colab":
        from rbox.colab.session import peer
        return peer(box), []
    if box.via == "instabox":
        return transport.peer(box.name, client().machine(box.machine)), []
    if box.via == "simular":
        from rbox.simular.api import Client
        from rbox.simular.settings import load
        return Client(load().key).peer(box.name, box.machine), []
    return tailscale(box.name, peers)


def devices(boxes: list[Box]) -> list["Device"]:
    from rbox.config import load_tailscale
    from rbox.tailscale.prune import inventory
    if not any(box.via == "tailscale" for box in boxes):
        return []
    try:
        return inventory()[1] if load_tailscale() is not None else []
    except (OSError, ValueError, RuntimeError):
        if not any(box.non_tailnet for box in boxes):
            raise
        return []

def provider_cli(boxes: list[Box]) -> str:
    if any(box.via == "colab" for box in boxes):
        from rbox.colab.settings import load, check_cli
        check_cli(load())
    if any(box.via == "simular" for box in boxes):
        from rbox.simular.settings import load as settings, check_cli
        check_cli(settings())
    return ", ".join(sorted({box.via for box in boxes}))
