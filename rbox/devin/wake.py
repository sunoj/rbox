# Wake a box's Devin session before work: read its status, message it only when it would
# sleep, and wait (bounded) until it runs. Never raises; the remote probe decides reachability.
from __future__ import annotations

import sys
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from rbox.devin import api, settings

if TYPE_CHECKING:
    from rbox.config import Box

RUN_WAIT = 90.0
POLL = 3.0
RESEND = 120
THAW = 180
# Sent to an agent with root on the box: fixed text, no repository, address or credential.
MESSAGE = ("Stay awake for the next {hours} hours: use the wait tool in a loop for that long, then stop. "
           "This machine is in use as a build box. Do not run, change or inspect anything on it, "
           "and do not reply with anything except one short line.")
SLEEPY = ("waiting_for_user", "waiting_for_approval", "finished", None)
WAKEABLE = ("inactivity", "user_request", None)
STARTING = ("new", "claimed", "resuming")


def say(text: str) -> None:
    print(f"rbox: {text}", file=sys.stderr)


def wake(box: Box, action: str, client: api.Client | None = None,
         sleep: Callable[[float], None] = time.sleep) -> None:
    session = box.devin
    if session is None or action == "submit":
        return
    try:
        if client is None:
            config = settings.load()
            client = api.Client(config.org, settings.load_key(config.key))
        current = client.status(session.session)
        if current.status == "running" and current.detail not in SLEEPY:
            return
        if current.status in ("exit", "error"):
            say(f"{box.name}: Devin session ended ({current.status}); start a new session "
                "and set devin.session")
            return
        if current.status == "suspended" and current.detail not in WAKEABLE:
            say(f"{box.name}: Devin session suspended ({current.detail}); not woken")
            return
        if current.status in ("running", "suspended"):
            send(box, client, current, session.awake_hours)
        if current.status != "running":
            wait_running(box, client, sleep)
    except (api.ApiError, ValueError, OSError, RuntimeError) as error:
        say(f"wake {box.name} failed: {error}; continuing")


def send(box: Box, client: api.Client, current: api.Status, hours: int) -> None:
    from rbox.config import state_dir
    from rbox.wake import recent, record
    path = state_dir() / "devin" / box.name
    if current.status == "running" and recent(path, time.time(), RESEND):
        return
    client.message(box.devin.session if box.devin else "", MESSAGE.format(hours=hours))
    record(path, time.time())
    if current.status == "suspended":
        record(path.with_name(f"{box.name}.woke"), time.time())
        say(f"woke {box.name} (Devin session {current.detail or 'suspended'})")
    else:
        say(f"asked {box.name}'s Devin session to stay awake for {hours} h")


def thawing(box: Box) -> bool:
    """True for THAW seconds after this Mac woke the box's suspended session."""
    from rbox.config import state_dir
    from rbox.wake import recent
    return recent(state_dir() / "devin" / f"{box.name}.woke", time.time(), THAW)


def wait_running(box: Box, client: api.Client, sleep: Callable[[float], None]) -> None:
    session = box.devin.session if box.devin else ""
    deadline = time.monotonic() + RUN_WAIT
    while time.monotonic() < deadline:
        sleep(POLL)
        current = client.status(session)
        if current.status == "running":
            return
        if current.status not in STARTING + ("suspended",):
            break
    say(f"{box.name}: Devin session is not running yet; continuing")
