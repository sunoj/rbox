# Background recovery of reset boxes that automatic selection ranks last and so never uses.
# Exports READY, start and run: one detached heal per box, single-flight, with failure backoff.
# A heal is the box's ordinary next use, so the automatic ensure's ownership guards still apply.
import fcntl
import json
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from rbox import peer_cache, runner
from rbox.config import Box, state_dir
from rbox.remote import Remote

# The only readiness label that starts a heal; a foreign stamp needs an explicit ensure.
READY = "RESET: auto-ensure on next use"
# Seconds after a failed heal before selection starts another for the same box.
BACKOFF = 1800
ENTRY = Path(__file__).resolve().parents[1] / "bin" / "rbox"


def directory() -> Path:
    path = state_dir() / "heal"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


@contextmanager
def held(name: str) -> Iterator[bool]:
    """Yield whether this process holds the box's heal lock; never waits for it."""
    with (directory() / f"{name}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def backing_off(name: str, now: float) -> bool:
    try:
        failed = json.loads((directory() / f"{name}.json").read_text()).get("failed_at")
    except (OSError, ValueError, AttributeError):
        return False
    return type(failed) in (int, float) and 0 <= now - failed < BACKOFF


def start(names: list[str]) -> None:
    """Start a detached `rbox heal` for each box not already healing or backing off."""
    for name in names:
        try:
            if backing_off(name, time.time()):
                continue
            with held(name) as free:
                if not free:
                    continue
            runner.spawn([sys.executable, str(ENTRY), "heal", name],
                         output=directory() / f"{name}.log")
        except OSError as error:
            # A heal is best effort: local state trouble must never cost the caller its box.
            print(f"rbox: warning: {name} heal not started: {error}", file=sys.stderr)
            continue
        print(f"rbox: {name} was reset; healing in the background", file=sys.stderr)


def run(box: Box) -> int:
    """Use the box once; a pending reset makes that use run the automatic ensure."""
    with held(box.name) as free:
        if not free or backing_off(box.name, time.time()):
            print(f"rbox: {box.name} heal already running or backing off", file=sys.stderr)
            return 0
        record = directory() / f"{box.name}.json"
        try:
            remote = Remote(box)
            # Refuse ambiguous live devices before the use records a reset it cannot complete.
            remote.check_automatic()
            remote.execute("true").check()
        except (OSError, ValueError, RuntimeError, peer_cache.Refused) as error:
            record.write_text(json.dumps({"failed_at": time.time(), "error": str(error)[:500]}))
            print(f"rbox: {box.name} heal failed: {error}", file=sys.stderr)
            return 1
        record.unlink(missing_ok=True)
        print(f"rbox: {box.name} healed")
        return 0
