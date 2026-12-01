# Recover original detached jobs after verified box loss, without rerunning them.
# Exports observe; depends on job identity records, transport and jobs.
import math
import sys
import time
from collections.abc import Callable

from rbox import discovery
from rbox.remote import Remote
from rbox.resolver import Peer, resolve, status
from rbox.runner import POLL_TIMEOUT
from rbox.job_records import Plan, load

RECOVERY_TIMEOUT = 900.0
INFRASTRUCTURE_EXIT = 76
Reader = Callable[[Remote, str, float], int]


def lost(remote: Remote, plan: Plan) -> bool:
    try:
        peers = discovery.status([remote.box], lambda: status(POLL_TIMEOUT))
        peer, _ = discovery.resolve(remote.box, peers, resolve)
    except (OSError, ValueError, RuntimeError):
        return True
    return not peer.online or peer.identity != plan.identity


def reconnect(remote: Remote, timeout: float = RECOVERY_TIMEOUT) -> Peer:
    deadline = time.monotonic() + timeout
    delay = 1.0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"box did not return within {timeout:g} s")
        try:
            peers = discovery.status([remote.box], lambda: status(min(POLL_TIMEOUT, remaining)))
            peer, _ = discovery.resolve(remote.box, peers, resolve)
            if peer.online:
                return peer
        except (OSError, ValueError, RuntimeError):
            pass
        time.sleep(min(delay, max(0, deadline - time.monotonic())))
        delay = min(30, delay * 2)


def original_state(remote: Remote, job: str) -> str:
    from rbox.jobs import job_path
    path = job_path(job)
    result = remote.execute(f'''if [ ! -d {path} ]; then echo lost
elif [ -f {path}/exit ]; then echo completed
elif [ -f {path}/pid ] && kill -0 "$(cat {path}/pid)" 2>/dev/null; then echo running
else echo uncertain; fi''', timeout=POLL_TIMEOUT).check()
    value = result.stdout.decode().strip()
    if value not in ("completed", "running", "lost"):
        raise RuntimeError("Original job still exists; cannot confirm loss; inspect it manually")
    return value


def outcome(detail: str, code: int = INFRASTRUCTURE_EXIT) -> int:
    print(f"rbox: infrastructure: box lost mid-job; {detail}", file=sys.stderr)
    return code


def unknown(detail: str = "") -> int:
    from rbox import exec_result
    result = exec_result.CURRENT.get()
    exec_result.mark("unknown", "box_lost", job=result.job if result else None, detail=detail)
    message = ("job state unknown or lost; NOT rerun — "
               "re-run the command if it is safe to repeat")
    return outcome(message + (f" ({detail})" if detail else ""))


def observe(remote: Remote, job: str, timeout: float, reader: Reader) -> int:
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("wait timeout must be positive and finite")
    plan = load(job, remote)
    if plan is None:
        return reader(remote, job, timeout)
    remote.expected_identity = plan.identity
    try:
        return reader(remote, job, timeout)
    except (OSError, ValueError, RuntimeError):
        if not lost(remote, plan):
            raise
        print(f"rbox: {remote.box.name}: lost mid-job; waiting up to 15 min", file=sys.stderr)
    try:
        peer = reconnect(remote)
        fresh = Remote(remote.box, quiet=True)
        fresh.expected_identity = peer.identity
        state = original_state(fresh, job)
        if state != "lost":
            code = reader(fresh, job, timeout)
            return outcome(f"original job recovered; exit {code}", code)
        return unknown()
    except (OSError, ValueError, RuntimeError) as error:
        return unknown(str(error))
