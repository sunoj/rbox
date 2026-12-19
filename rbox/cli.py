# Command line parsing and local diagnostics.
# Exports main; depends on the box configuration and remote services.
from __future__ import annotations

import argparse
import shutil
import sys
import time
import tarfile
import tempfile
import json
from pathlib import Path
from typing import Callable
from rbox import discovery
from rbox.config import Box, load, state_dir
from rbox.remote import Remote
from rbox.resolver import resolve, status
from rbox.state import State
from rbox.ensure import ensure
from rbox import clean, heal, jobs, pick, transfer, scheduling, fleet, tasks, results, reachability, wake
from rbox.fleet_columns import age_column, free_column
from rbox.tailscale import prune as tailscale
from rbox import exec_result, job_cancel, peer_cache
from rbox.colab import stop


def doctor() -> int:
    failed = False
    checks: list[tuple[str, Callable[[], str]]] = [("Python", lambda: sys.version.split()[0]),
              ("transport", lambda: (shutil.which("tailscale") or _missing())
               if any(box.via == "tailscale" for box in load()) else "not configured"),
              ("providers", lambda: discovery.provider_cli(load())),
              ("config", lambda: f"{len(load())} boxes"), ("state", writable),
              ("Discovery", doctor_peers)]
    for label, check in checks:
        try:
            print(f"OK {label}: {check()}")
        except (OSError, ValueError, RuntimeError) as error:
            print(f"FAIL {label}: {error}")
            failed = True
    return int(failed)


def doctor_peers() -> str:
    boxes = load()
    peers, failure = discovery.fleet_status(boxes, status)
    samples = {sample.name: sample for sample in fleet.collect(boxes, peers, failure)}
    for name, sample in samples.items():
        if sample.probe.startswith(("RESET:", "STALE:", "FOREIGN STAMP:", "absent:")):
            print(f"{name}: {sample.probe}")
    return f"{len(peers)} peers"


def _missing() -> str:
    raise RuntimeError("not found on PATH")


def writable() -> str:
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryFile(dir=directory):
        pass
    return str(directory)


def list_boxes() -> int:
    boxes = load()
    devices = discovery.devices(boxes)
    peers, failure = discovery.checked_status(boxes, status)
    if failure is not None:
        if not any(box.non_tailnet for box in boxes):
            raise reachability.ProbeError(failure, time.time(), step=reachability.discovery_step(failure))
        print(f"rbox: tailscale discovery failed: {failure}", file=sys.stderr)
    samples = {sample.name: sample for sample in fleet.collect(boxes, peers, failure)}
    print("BOX DNS IP ONLINE STATE FREE HOLDER REPO AGE IDLE WAITING PROBE_AGE")
    failed = False
    for box in boxes:
        exclusions = f" exclude_repos={json.dumps(box.exclude_repos)}" if box.exclude_repos else ""
        try:
            peer, stale = discovery.resolve(box, peers, resolve)
            state = State(box.name)
            reset = state.is_reset(peer, stale)
            count = len(tailscale.stale_devices(box.name, peer, devices))
            probe, sample = samples[box.name].probe, samples[box.name]
            flags = [flag for flag in ("RESET" if reset else "", f"STALE {count}" if count else "",
                     probe if probe != "ok" else "", "LOW" if fleet.low(box, sample) else "",
                     "ROLLBACK-PRONE" if sample.rollback_prone else "") if flag]
            print(f"{box.name} {peer.dns} {peer.ip} {str(peer.online).lower()} "
                  f"{' '.join(flags) or '-'} {free_column(samples[box.name])} "
                  f"{age_column(samples[box.name])}{exclusions}")
            for old in stale:
                print(f"  stale: {old.dns} ({'online' if old.online else 'offline'})")
        except (OSError, ValueError, RuntimeError) as error:
            print(f"{samples[box.name].probe} (probe age {age_column(samples[box.name])}): "
                  f"{error}{exclusions}")
            failed = True
    return int(failed)


def status_boxes() -> int:
    boxes = load()
    peers, failed = discovery.checked_status(boxes, status)
    exclusions = {box.name: {"exclude_repos": box.exclude_repos} for box in boxes if box.exclude_repos}
    samples = [dict(fleet.encode(sample), **exclusions.get(sample.name, {}))
               for sample in fleet.collect(boxes, peers, failed)]
    print(json.dumps({"boxes": samples}, allow_nan=False))
    if failed is not None:
        print(f"rbox: fleet discovery failed: {failed}", file=sys.stderr)
        return 1
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="rbox")
    commands = root.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="show every box with its shared probe, reset state and free disk")
    status = commands.add_parser("status", help="probe every box: reachability, stamp, lock, load and disk")
    status.add_argument("--json", action="store_true", help="print a machine-readable snapshot")
    commands.add_parser("doctor", help="check local prerequisites, the config and the state directory")
    prune = commands.add_parser("prune-stale", help="delete stale devices and restore box names")
    prune.add_argument("--dry-run", action="store_true")
    prune.add_argument("box", nargs="*")
    select = commands.add_parser("pick", help="choose an online box by lock, stamp, priority and load")
    select.add_argument("--tool", metavar="NAME", action="append", default=[],
                        help="require a declared tool (repeatable)")
    select.add_argument("--repo", help="repository path or name for warm-box affinity")
    select.add_argument("--exclude", metavar="NAME", action="append", default=[],
                        help="exclude a box name (repeatable)")
    restore = commands.add_parser(
        "ensure", help="bring a box to its declared environment; a no-op when current")
    restore.add_argument("box")
    restore.add_argument("--force", action="store_true", help="bootstrap even when the stamp matches")
    restore.add_argument("--lock-timeout", type=float, default=jobs.LOCK_TIMEOUT)
    commands.add_parser("heal", help="ensure a reset box through its automatic path "
                        "(pick and auto selection start this in the background)").add_argument("box")
    ssh = commands.add_parser(
        "ssh", help="interactive shell, or run a command on the box",
        description="With no command, open an interactive shell. A single argument is a remote "
                    "shell command line, as with ssh: rbox ssh box 'df -h / | tail -1; uptime'. "
                    "Several arguments are quoted word by word and run as one program: "
                    "rbox ssh box -- ls -l 'a b'.")
    ssh.add_argument("box")
    ssh.add_argument("command", nargs=argparse.REMAINDER)
    work_commands(commands)
    tasks.add_commands(commands)
    results.add_commands(commands)
    clean.add_command(commands)
    stop.add_command(commands)
    return root


def remote_directory(path: str) -> str:
    home = str(Path.home())
    if path == home or path.startswith(home + "/"):
        rewritten = "~" + path[len(home):]
        print(f"rbox: rewrote local home path {path} to {rewritten}; quote ~ to silence this",
              file=sys.stderr)
        return rewritten
    return path


def work_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    copy = commands.add_parser("sync", help="copy a Git checkout with its tracked edits to a box")
    copy.add_argument("box", help="box name, or auto to pick for this repository")
    copy.add_argument("local")
    copy.add_argument("--to", type=remote_directory)
    copy.add_argument("--full", action="store_true",
                      help="send full available history instead of shallow/incremental history")
    run = commands.add_parser("run", help="start a detached command on a box and print its job id")
    run.add_argument("box", help="box name, or auto to pick for this repository")
    run.add_argument("--dir", default="~", type=remote_directory)
    run.add_argument("--jobs", type=int)
    run.add_argument("--repo", help="repository path or name (inferred from --dir by default)")
    execute = commands.add_parser(
        "exec", help="sync a checkout, run a command, stream its log and exit with its code")
    execute.add_argument("box", help="box name, or auto to pick for this repository")
    execute.add_argument("local")
    execute.add_argument("--to", type=remote_directory)
    execute.add_argument("--jobs", type=int)
    execute.add_argument("--result-file", metavar="PATH", help="atomically write a typed exec outcome")
    execute.add_argument("--timeout", type=float, default=jobs.WAIT_TIMEOUT)
    for item in (copy, execute):
        item.add_argument("--untracked", action="store_true",
                          help="also send non-ignored untracked files, excluding target/")
    for item in (copy, run, execute):
        item.add_argument("--lock-timeout", type=float, default=jobs.LOCK_TIMEOUT)
    for item in (run, execute):
        item.add_argument("--env", action="append", default=[])
        item.add_argument("--cache-ttl", metavar="DURATION", help="target lifetime: <N>d or <N>h")
    job_cancel.parsers(commands)
    fetch = commands.add_parser("fetch", help="copy a file or directory back from a box")
    fetch.add_argument("box")
    fetch.add_argument("remote_path", type=remote_directory)
    fetch.add_argument("local_path")
    fetch.add_argument("--force", action="store_true", help="atomically replace a regular destination file")


def dispatch(args: argparse.Namespace, remote: Remote, command: list[str]) -> int:
    if args.action == "clean":
        return clean.run(remote, level=args.level, older_than=args.older_than,
                         dry_run=args.dry_run, all_targets=args.all_targets,
                         orphans=args.orphans, lock_timeout=args.lock_timeout, repo=args.repo,
                         targets=args.targets, expired=args.expired)
    if args.action == "ensure":
        return ensure(remote, args.force, lock_timeout=args.lock_timeout)
    if args.action == "ssh":
        return remote.shell(args.command[1:] if args.command[:1] == ["--"] else args.command)
    if args.action == "sync":
        print(transfer.sync(remote, args.local, args.to, full=args.full,
                            untracked=args.untracked, lock_timeout=args.lock_timeout))
    elif args.action == "run":
        print(jobs.start(remote, command, args.dir, args.jobs, env=args.env,
                         lock_timeout=args.lock_timeout, repo=args.repo, cache_ttl=args.cache_ttl))
    elif args.action == "exec":
        from rbox.exec_command import execute
        return execute(args, remote, command)
    elif args.action == "wait":
        return jobs.wait(remote, args.job, args.timeout)
    elif args.action == "cancel":
        return job_cancel.cancel(remote, args.job, args.timeout)
    elif args.action == "log":
        return jobs.log(remote, args.job, args.tail)
    elif args.action == "fetch":
        return transfer.fetch(remote, args.remote_path, args.local_path, force=args.force)
    return 0


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    command: list[str] = []
    if arguments[:1] in (["run"], ["exec"], ["submit"]) and "--" in arguments:
        separator = arguments.index("--")
        command = arguments[separator + 1:]
        arguments = arguments[:separator]
    args = parser().parse_args(arguments)
    with exec_result.session(getattr(args, "result_file", None)) as ready:
        return invoke(args, command) if ready else 1


def invoke(args: argparse.Namespace, command: list[str]) -> int:
    peer_cache.command = args.action
    try:
        if args.action in tasks.ACTIONS:
            return tasks.dispatch(args, command)
        if args.action == "results":
            return results.dispatch(args)
        # A --repo path keys by the repository containing it, the same way run/sync/exec do.
        if getattr(args, "repo", None):
            args.repo = scheduling.repo_key(args.repo)
        if args.action == "doctor":
            return doctor()
        if args.action == "list":
            return list_boxes()
        if args.action == "status":
            return status_boxes() if args.json else list_boxes()
        if args.action == "pick":
            return pick.pick(args.tool, args.exclude, args.repo)
        boxes: dict[str, Box] = {box.name: box for box in load()}
        if args.action == "stop":
            return stop.run(boxes, args.box)
        if args.action == "prune-stale":
            names = list(dict.fromkeys(args.box or boxes))
            for name in names:
                if name not in boxes:
                    raise ValueError(f"Unknown box: {name}")
            return tailscale.prune([boxes[name] for name in names], args.dry_run)
        if args.action == "heal":
            if args.box not in boxes:
                raise ValueError(f"Unknown box: {args.box}")
            return heal.run(boxes[args.box])
        box = pick.select_box(args, boxes)
        wake.wake(box, args.action)
        return dispatch(args, Remote(box), command)
    except jobs.JobCancelled as error:
        print(f"rbox: {error}", file=sys.stderr)
        return 79
    except (jobs.LockTimeout, peer_cache.Refused) as error:
        exec_result.failure(error)
        print(f"rbox: {error}", file=sys.stderr)
        return 75
    except jobs.DiskRefused as error:
        exec_result.failure(error)
        print(f"{error}", file=sys.stderr)
        return 69
    except (OSError, ValueError, RuntimeError, tarfile.TarError) as error:
        exec_result.failure(error)
        print(f"rbox: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt as error:
        exec_result.failure(error)
        return 130

