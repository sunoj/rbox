# Typed fleet snapshots from the shared list probe, with parallel failure isolation.
# Exports BoxStatus, collect and probe; depends on Remote and scheduling records.
import json
import math
import shlex
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TypedDict

from rbox import discovery, reachability, runner, scheduling
from rbox.scheduling import space
from rbox.config import Box
from rbox.ensure import stamp
from rbox.stamps.policy import readiness, reset_readiness
from rbox.remote import Remote, COLAB_ABSENT
from rbox.resolver import Peer, resolve, policy_denied
from rbox.state import State

PROBE_TIMEOUT = 10.0
# A relayed (DERP) first connection can miss PROBE_TIMEOUT; one longer retry bounds list at 30 s.
RETRY_TIMEOUT = 20.0
PROBE_SCRIPT = 'set -eu\n' + space.SHELL + '''rbox_disk "$HOME"
busy=0
if [ -f "$HOME/.rbox/lock" ]; then flock -n "$HOME/.rbox/lock" true || busy=$?; fi
case "$busy" in 0|1) ;; *) exit "$busy" ;; esac
printf '%s\\n' "$busy"
read -r load rest < /proc/loadavg
printf '%s\\n' "$load"
nproc
printf '%s\\n' "$(cat "$HOME/.rbox/stamp" 2>/dev/null || true)"
'''


@dataclass(frozen=True)
class Holder:
    job: str
    repo: str
    age_s: int
    idle_s: int | None = field(default=None, kw_only=True)
    received_bytes: int | None = field(default=None, kw_only=True)
    last_progress_at: float | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class SlotHolder(Holder):
    slot: int | None
    kind: str


@dataclass(frozen=True)
class BoxStatus:
    name: str
    online: bool = False
    ensured: bool = False
    free_gib: float | None = None
    load: float | None = None
    cpus: int | None = None
    holder: Holder | None = None
    waiting: int = 0
    warm_repos: tuple[str, ...] = ()
    jobs_running: int = 0
    busy: bool = False
    probe: str = "skipped"
    target_gib: dict[str, float | None] = field(default_factory=dict)
    probe_step: str | None = None
    probe_at: float | None = None
    probe_age_s: float | None = None
    holders: tuple[SlotHolder, ...] | None = None
    slots: int | None = None
    free_slots: int | None = None
    rollback_prone: bool = False
    path: str = ""
    delivery_rate_bytes_s: float | None = None
    peer_cache_age_s: float | None = None
    free_inodes: int | None = field(default=None, kw_only=True)  # set when inodes cap free_gib


def encode(sample: BoxStatus) -> dict[str, object]:
    return {key: value for key, value in asdict(sample).items()
            if key not in ("holders", "slots", "free_slots", "peer_cache_age_s", "free_inodes")
            or value is not None}


def number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("invalid fleet number")
    if not math.isfinite(value) or value < 0:
        raise ValueError("invalid fleet number")
    return float(value)


def count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("invalid fleet count")
    return value


def decode(value: object) -> BoxStatus:
    if not isinstance(value, dict):
        raise ValueError("invalid fleet box")
    for key in ("online", "ensured", "busy"):
        if type(value.get(key)) is not bool:
            raise ValueError("invalid fleet flag")
    if type(value.get("rollback_prone", False)) is not bool:
        raise ValueError("invalid fleet rollback flag")
    if not isinstance(value.get("name"), str):
        raise ValueError("invalid fleet name")
    if not isinstance(value.get("probe"), str) or not value["probe"]:
        raise ValueError("invalid fleet probe outcome")
    holder = value.get("holder")
    if holder is not None:
        if not isinstance(holder, dict) or not all(isinstance(holder.get(k), str) for k in ("job", "repo")):
            raise ValueError("invalid fleet holder")
        holder = Holder(holder["job"], holder["repo"], count(holder.get("age_s")), **holder_progress(holder))
    warm = value.get("warm_repos")
    if not isinstance(warm, list) or not all(isinstance(repo, str) for repo in warm):
        raise ValueError("invalid fleet warm repositories")
    cpus = None if value.get("cpus") is None else count(value["cpus"])
    if cpus == 0:
        raise ValueError("invalid fleet CPU count")
    targets = value.get("target_gib")
    if not isinstance(targets, dict) or not all(isinstance(repo, str) for repo in targets):
        raise ValueError("invalid fleet target sizes")
    return BoxStatus(value["name"], value["online"], value["ensured"],
                     None if value.get("free_gib") is None else number(value["free_gib"]),
                     None if value.get("load") is None else number(value["load"]), cpus,
                     holder, count(value.get("waiting")), tuple(warm),
                     count(value.get("jobs_running")), value["busy"], value["probe"],
                     {repo: None if size is None else number(size) for repo, size in targets.items()},
                     probe_step(value.get("probe_step")), optional_number(value.get("probe_at")),
                     optional_number(value.get("probe_age_s")),
                     decode_holders(value.get("holders")),
                     None if value.get("slots") is None else count(value["slots"]),
                     None if value.get("free_slots") is None else count(value["free_slots"]),
                     value.get("rollback_prone", False), str(value.get("path", "")),
                     optional_number(value.get("delivery_rate_bytes_s")),
                     optional_number(value.get("peer_cache_age_s")),
                     free_inodes=None if value.get("free_inodes") is None else count(value["free_inodes"]))


def decode_holders(value: object) -> tuple[SlotHolder, ...] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise ValueError("invalid fleet holders")
    holders = []
    for raw in value:
        if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) for k in ("job", "repo", "kind")):
            raise ValueError("invalid fleet slot holder")
        holders.append(SlotHolder(raw["job"], raw["repo"], count(raw.get("age_s")),
                                  None if raw.get("slot") is None else count(raw["slot"]),
                                  raw["kind"], **holder_progress(raw)))
    return tuple(holders)


class HolderProgress(TypedDict):
    idle_s: int | None
    received_bytes: int | None
    last_progress_at: float | None


def holder_progress(raw: dict[str, object]) -> HolderProgress:
    return {"idle_s": None if raw.get("idle_s") is None else count(raw["idle_s"]),
            "received_bytes": None if raw.get("received_bytes") is None else count(raw["received_bytes"]),
            "last_progress_at": optional_number(raw.get("last_progress_at"))}


def optional_number(value: object) -> float | None:
    return None if value is None else number(value)


def probe_step(value: object) -> str | None:
    if value is not None and value not in reachability.STEPS:
        raise ValueError("invalid fleet probe step")
    return str(value) if value is not None else None


def low(box: Box, sample: BoxStatus) -> bool:
    """Below the admission floor, the next build on this box is refused."""
    return sample.free_gib is not None and sample.free_gib < box.free_floor_gib


def probe(box: Box, peer: Peer, timeout: float = PROBE_TIMEOUT, reset: bool = False) -> BoxStatus:
    """The activity probe; on a reset box it reads only, so the reset stays recorded for ensure."""
    if box.via == "colab" and peer.path == "absent":
        return BoxStatus(box.name, online=False, probe=COLAB_ABSENT)
    remote = Remote(box, quiet=True, observation=box.via == "colab")
    remote.peer = peer
    if reset:
        remote.state.persist = False
        remote.state.data["reset_pending"] = True
    command = PROBE_SCRIPT + scheduling.record_tool()
    overlay = Path(__file__).with_name("sync_progress.py").read_text()
    overlay += '\nimport sys; print(json.dumps(overlay(Path.home()/".rbox", json.load(sys.stdin))))'
    command += (scheduling.record_command("snapshot", "") +
                ' "$busy" | python3 -c ' + shlex.quote(overlay) + '\n')
    command += scheduling.target_cap.report()
    command += '\nif [ -f /run/agent-store-fuse/launch-id ]; then echo 1; else echo 0; fi\n'
    sample = reachability.probe(remote, "bash -c " + shlex.quote(command), timeout=timeout)
    result = sample.check()
    fields = result.stdout.decode().splitlines()
    if len(fields) != 8 or fields[1] not in ("0", "1") or fields[7] not in ("0", "1"):
        raise ValueError("invalid fleet probe")
    disk, busy, load, cpus, actual, metadata, targets, rollback = fields
    free, *inodes = disk.split()
    queue = json.loads(metadata)
    if not isinstance(queue, dict):
        raise ValueError("invalid queue probe")
    holder = None if queue.get("holder") == "-" else {
        "job": queue.get("holder"), "repo": queue.get("repo"),
        "age_s": queue.get("age"), **holder_progress(queue)}
    label = readiness(remote, actual, stamp(box))
    decoded = decode({"name": box.name, "online": peer.online, "probe": label,
                   "ensured": label == "ok",
                   "free_gib": number(int(free)) / 1024 ** 2, "load": float(load), "cpus": int(cpus),
                   "holder": holder, "busy": busy == "1", "waiting": queue.get("waiting"),
                   "warm_repos": queue.get("warm_repos"), "jobs_running": queue.get("jobs_running"),
                   "target_gib": json.loads(targets), "holders": queue.get("holders"),
                   "slots": queue.get("slots"), "free_slots": queue.get("free_slots"),
                   "rollback_prone": rollback == "1",
                   "free_inodes": int(inodes[0]) if inodes else None})
    return replace(decoded, probe_step="ok", probe_at=sample.checked_at, probe_age_s=sample.age_s)


def attempt(box: Box, peer: Peer, reset: bool = False) -> BoxStatus:
    """Retry a timeout once; lack of stdout is not evidence that the peer is offline."""
    for timeout in (PROBE_TIMEOUT, RETRY_TIMEOUT):
        try:
            return probe(box, peer, timeout, reset)
        except (reachability.ProbeError, runner.CommandTimeout) as error:
            step = error.step if isinstance(error, reachability.ProbeError) else "timeout"
            if step != "timeout":
                raise
            if step == "timeout" and timeout == PROBE_TIMEOUT:
                continue
            checked_at = error.checked_at if isinstance(error, reachability.ProbeError) else time.time()
            phase = " during remote-command" if getattr(error, "started", False) else ""
            return BoxStatus(box.name, online=peer.online, probe=step + phase,
                             probe_step=step, probe_at=checked_at, probe_age_s=reachability.age(checked_at))
    raise AssertionError("unreachable probe retry state")


def reason(error: BaseException) -> str:
    detail = error.detail if isinstance(error, reachability.ProbeError) else str(error)
    text = " ".join(detail.split()) or type(error).__name__
    limit = 240 if reachability.provider_step(error) else 60  # bounded upstream; names its own step
    return text if len(text) <= limit else text[:limit - 3] + "..."


def observe(box: Box, peer: Peer, stale: list[Peer], reset: bool) -> BoxStatus:
    """One box's worker: the activity probe, then, on a reset box it could not finish, the stamp read."""
    try:
        sample = attempt(box, peer, reset)
    except (OSError, ValueError, RuntimeError) as error:
        return failed(box, peer, stale, error)
    if reset and sample.probe_step == "timeout":
        return replace(sample, probe=reset_readiness(box, peer))
    return sample


def failed(box: Box, peer: Peer, stale: list[Peer], error: BaseException) -> BoxStatus:
    reset = State(box.name).is_reset(peer, stale, policy_denied=policy_denied(error))
    step = error.step if isinstance(error, reachability.ProbeError) else reachability.failing_step(error)
    label = reason(error) if step in reachability.PROVIDER_STEPS else f"{step}: {reason(error)}"
    checked_at = error.checked_at if isinstance(error, reachability.ProbeError) else time.time()
    return BoxStatus(box.name, online=peer.online, probe=reset_readiness(box, peer) if reset else label,
                     probe_step=step, probe_at=checked_at, probe_age_s=reachability.age(checked_at))


def collect(boxes: list[Box], peers: list[Peer],
            discovery_error: BaseException | None = None) -> list[BoxStatus]:
    """Online is a peer-map hint; every resolved peer gets an authenticated probe."""
    values = {box.name: BoxStatus(box.name) for box in boxes}
    with ThreadPoolExecutor(max_workers=max(1, len(boxes))) as pool:
        pending = []
        for box in boxes:
            try:
                peer, stale = discovery.resolve(box, peers, resolve)
            except (OSError, ValueError, RuntimeError) as error:
                checked_at = time.time()
                step = reachability.discovery_step(discovery_error) if discovery_error else "dns"
                provider = reachability.provider_step(error)
                step, label = (provider, reason(error)) if provider else (step, step)
                values[box.name] = replace(values[box.name], probe=label, probe_step=step,
                                           probe_at=checked_at, probe_age_s=reachability.age(checked_at))
                continue
            # A reset box gets the same activity probe, read-only; its stamp read names it if that fails.
            reset = not (box.via == "colab" and peer.path == "absent") and State(box.name).is_reset(peer, stale)
            pending.append((box.name, peer, pool.submit(observe, box, peer, stale, reset)))
        for name, _, future in pending:
            values[name] = future.result()
    from rbox.delivery.rates import rate
    found = {name: peer for name, peer, _ in pending}
    for name, peer in ((name, found.get(name)) for name in values):
        values[name] = replace(values[name], path=peer.path if peer else "", delivery_rate_bytes_s=rate(name),
                               peer_cache_age_s=peer.cache_age if peer else None)
    return list(values.values())
