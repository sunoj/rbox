# Select boxes and report free disk using parallel, bounded build-user probes.
# Exports Sample, rank, pick and select_box; depends on config, resolver and Remote.
# Ranking starts background heals of the reset boxes it places behind the chosen box.
import argparse
import math
import sys
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable

from rbox import discovery
from rbox.config import Box, load, repo_name
from rbox import heal, scheduling, tools
from rbox.ensure import stamp
from rbox.stamps.policy import readiness, reset_readiness
from rbox.remote import Remote
from rbox.resolver import Peer, resolve, status, unusable, policy_denied
from rbox.scheduling import space
from rbox.state import State

PROBE_TIMEOUT = 10.0
PROBE_SCRIPT = 'set -eu\n' + space.SHELL + '''mkdir -p "$HOME/.rbox"
busy=0
flock -n "$HOME/.rbox/lock" true || busy=$?
case "$busy" in 0|1) ;; *) exit "$busy" ;; esac
read -r load rest < /proc/loadavg
cpus=$(nproc)
printf '%s\\n' "$busy" "$load" "$cpus" "$(rbox_disk "$HOME")"
cat "$HOME/.rbox/stamp" 2>/dev/null || true
'''


@dataclass(frozen=True)
class Sample:
    busy: bool
    ensured: bool
    load: float
    free_kib: int
    warm: bool = False
    wait: float = -1
    reset: bool = False
    readiness: str = "ok"
    free_slots: int | None = None
    holders: str = ""
    free_inodes: int | None = None  # set when inodes, not blocks, cap free_kib


def probe(box: Box, peer: Peer, repo: str | None = None) -> Sample:
    remote = Remote(box, quiet=True)
    remote.peer = peer
    script = PROBE_SCRIPT
    script = script.replace('cat "$HOME/.rbox/stamp" 2>/dev/null || true',
                            'printf "%s\\n" "$(cat "$HOME/.rbox/stamp" 2>/dev/null || true)"')
    script += scheduling.record_tool()
    script += scheduling.record_command("snapshot", repo_name(repo) if repo else "") + ' "$busy"\n'
    result = remote.execute("bash -s", data=script.encode(), timeout=PROBE_TIMEOUT).check()
    fields = result.stdout.decode().splitlines()
    metadata = json.loads(fields.pop()) if fields and fields[-1].startswith("{") else {}
    if not isinstance(metadata, dict):
        raise ValueError("invalid affinity probe")
    if len(fields) not in (4, 5) or fields[0] not in ("0", "1"):
        raise ValueError("invalid probe response")
    load, cpus = float(fields[1]), int(fields[2])
    if not math.isfinite(load) or load < 0 or cpus <= 0:
        raise ValueError("invalid probe load or CPU count")
    disk, *inodes = fields[3].split()
    free_kib, inode_cap = int(disk), int(inodes[0]) if inodes else None
    if free_kib < 0:
        raise ValueError("invalid probe available disk space")
    label = readiness(remote, fields[4] if len(fields) == 5 else "", stamp(box))
    warm, wait = metadata.get("warm", False), metadata.get("wait", -1)
    if type(warm) is not bool or type(wait) not in (int, float) or not math.isfinite(wait):
        raise ValueError("invalid affinity probe")
    free = metadata.get("free_slots")
    if free is not None and (type(free) is not int or free < 0):
        raise ValueError("invalid free slots")
    holders = metadata.get("holders", [])
    detail = " | ".join(f"slot {h['slot']}: {h['kind']} {h['job']} {h['repo']} {h['age_s']}s"
                        for h in holders)
    repo_busy = any(h["repo"] == repo for h in holders) if repo else False
    busy = (free == 0 or repo_busy) if free is not None else fields[0] == "1"
    return Sample(busy, label == "ok", load / cpus, free_kib, warm, float(wait),
                  readiness=label, free_slots=free, holders=detail, free_inodes=inode_cap)


def rank(boxes: list[Box], peers: list[Peer],
         probe_box: Callable[[Box, Peer], Sample] | None = None,
         *, repo: str | None = None) -> list[Box]:
    probe_box = probe_box or (lambda box, peer: probe(box, peer, repo))
    policy_repo = repo
    if policy_repo is None and any(box.exclude_repos for box in boxes):
        policy_repo = repo_name(str(scheduling.path_repo()))
    ranked: list[tuple[Box, Sample, int]] = []
    dropped: list[tuple[Box, str]] = []
    with ThreadPoolExecutor(max_workers=max(1, len(boxes))) as pool:
        pending = []
        for order, box in enumerate(boxes):
            if box.trust == "low" or box.via == "colab":
                continue
            try:
                box.require_repo(policy_repo)
                peer, stale = discovery.resolve(box, peers, resolve)
                if State(box.name).is_reset(peer, stale):
                    if peer.cache_age is not None:
                        raise ValueError("identity/reset unverified from the cached peer map")
                    pending.append((box, order, peer, stale, pool.submit(reset_sample, box, peer)))
                    continue
                blocked = unusable(peer)
                if blocked:
                    raise ValueError(blocked)
                pending.append((box, order, peer, stale, pool.submit(probe_box, box, peer)))
            except ValueError as error:
                dropped.append((box, str(error)))
        for box, order, peer, stale, future in pending:
            try:
                sample = future.result()
                if not sample.reset and sample.free_kib < box.free_floor_gib * 1024 ** 2:
                    inodes = "" if sample.free_inodes is None else f"; {sample.free_inodes} inodes free"
                    gib = sample.free_kib / 1024 ** 2
                    dropped.append((box, f"below min_free_gib ({gib:.1f} GiB free{inodes})"))
                    continue
                ranked.append((box, sample, order))
            except Exception as error:
                if peer.cache_age is None and State(box.name).is_reset(
                        peer, stale, policy_denied=policy_denied(error)):
                    ranked.append((box, reset_sample(box, peer), order))
                else:
                    dropped.append((box, f"probe failed: {error}"))
    idle_priority = min((box.priority for box, sample, _ in ranked
                         if not sample.busy and not sample.reset), default=None)
    ranked.sort(key=lambda item: ranking_key(*item, repo, idle_priority))
    report(ranked, dropped)
    # Reset boxes rank last, so selection alone would never use, and so never heal, them.
    heal.start([box.name for box, sample, _ in ranked[1:]
                if sample.reset and sample.readiness == heal.READY])
    return [box for box, _, _ in ranked]


def report(ranked: list[tuple[Box, Sample, int]], dropped: list[tuple[Box, str]]) -> None:
    for box, sample, _ in ranked:
        if sample.reset:
            print(f"rbox: {box.name} {sample.readiness} tools {','.join(box.tools) or '-'}",
                  file=sys.stderr)
            continue
        print(f"rbox: {box.name} {'busy' if sample.busy else 'idle'} "
              f"{'ensured' if sample.ensured else sample.readiness} "
              f"load {sample.load:g} priority {box.priority} "
              f"warm {sample.warm} wait {sample.wait:g}s tools {','.join(box.tools) or '-'}" +
              (f" slots {sample.free_slots}/{box.slots} free; {sample.holders}"
               if sample.free_slots is not None else ""), file=sys.stderr)
    for box, reason in dropped:
        print(f"rbox: {box.name} {' '.join(reason.split())} "
              f"tools {','.join(box.tools) or '-'}", file=sys.stderr)


def reset_sample(box: Box, peer: Peer) -> Sample:
    return Sample(False, False, 0, 0, reset=True, readiness=reset_readiness(box, peer))


def ranking_key(box: Box, sample: Sample, order: int,
                repo: str | None,
                idle_priority: int | None) -> tuple[bool, bool, bool, bool, bool, int, float, int, int]:
    affinity = repo is not None and (not sample.busy or 0 <= sample.wait <= box.scheduling.wait_budget)
    warm_affinity = affinity and sample.warm and (idle_priority is None or box.priority <= idle_priority)
    return (sample.reset, not warm_affinity,
            not (affinity and box.scheduling.preferred.get(repo or "") == box.name),
            sample.busy, not sample.ensured, box.priority, sample.load, -sample.free_kib, order)


def pick(requested_tools: list[str] | None = None, exclude: list[str] | None = None,
         repo: str | None = None) -> int:
    try:
        for name in requested_tools or []:
            if name not in tools.REGISTRY:
                raise ValueError(f"Unknown tool: {name}")
        boxes = [box for box in load() if all(name in box.tools for name in requested_tools or [])
                 and box.name not in (exclude or []) and box.trust != "low" and box.via != "colab"]
        eligible = rank(boxes, status(PROBE_TIMEOUT), repo=repo_name(repo) if repo else None) if boxes else []
        if not eligible:
            raise ValueError("no eligible boxes")
    except (OSError, ValueError, RuntimeError) as error:
        print(f"rbox: {' '.join(str(error).split())}", file=sys.stderr)
        return 1
    print(eligible[0].name)
    return 0


def select_box(args: argparse.Namespace, boxes: dict[str, Box]) -> Box:
    box = boxes.get(args.box)
    auto = box is None and args.box == "auto"
    if args.action in ("run", "sync", "exec") and (auto or (box and box.exclude_repos)):
        if args.action == "run":
            repo = args.repo or scheduling.directory_repo(args.dir)
            args.repo = repo
        else:
            repo = scheduling.repo_key(args.local)
        if box is not None:
            box.require_repo(repo)
            return box
        eligible = rank(list(boxes.values()), discovery.status(
            [box for box in boxes.values() if box.trust != "low"], status), repo=repo)
        if not eligible:
            raise ValueError("no eligible boxes")
        return eligible[0]
    if box is not None:
        return box
    raise ValueError(f"Unknown box: {args.box}")
