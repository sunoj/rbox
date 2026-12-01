# Synchronous exec validation, synchronization and job observation.
# Exports execute; uses the optional outcome tracker alongside existing job services.
import argparse
import math
from rbox import exec_result, jobs, scheduling, transfer
from rbox.config import parse_cache_ttl
from rbox.remote import Remote
import sys


def execute(args: argparse.Namespace, remote: Remote, command: list[str]) -> int:
    exec_result.mark("not_started", "launch_error")
    if args.cache_ttl is not None:
        parse_cache_ttl(args.cache_ttl)
    jobs.validate_run(command, remote.box.jobs if args.jobs is None else args.jobs,
                      args.env, args.lock_timeout)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise ValueError("wait timeout must be positive and finite")
    exec_result.mark("not_started", "sync_failed")
    directory = transfer.sync(remote, args.local, args.to, untracked=args.untracked,
                              lock_timeout=args.lock_timeout, command=command, env=args.env)
    exec_result.mark("not_started", "launch_error")
    job = jobs.start(remote, command, directory, args.jobs, env=args.env,
                     lock_timeout=args.lock_timeout, repo=scheduling.repo_key(args.local),
                     cache_ttl=args.cache_ttl)
    exec_result.mark("unknown", "internal_error", job=job)
    print(f"rbox: job {job}", file=sys.stderr, flush=True)
    return jobs.follow(remote, job, args.timeout)
