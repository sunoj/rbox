# Durable task CLI registration and dispatch.
# Keeps submit, resume and observation separate; delegates storage and execution to task modules.
from __future__ import annotations

import argparse
import json
import sys

ACTIONS = ("submit", "resume", "task", "task-log", "tasks", "task-discard", "task-fetch",
           "usage", "task-cancel")


def add_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    from rbox import usage
    usage.add_command(commands)
    submit = commands.add_parser("submit", help="freeze a task locally; optionally request box wake")
    submit.add_argument("box")
    submit.add_argument("local")
    submit.add_argument("--jobs", type=int)
    submit.add_argument("--env", action="append", default=[])
    submit.add_argument("--untracked", action="store_true")
    submit.add_argument("--output", action="append", default=[], metavar="PATH")
    submit.add_argument("--cache-ttl", metavar="DURATION", help="target lifetime: <N>d or <N>h")
    resume = commands.add_parser("resume", help="deliver the original frozen task to its bound box")
    resume.add_argument("task")
    resume.add_argument("--box", help="rebind only a provably undelivered task")
    resume.add_argument("--lock-timeout", type=float, default=60, metavar="S")
    inventory = commands.add_parser("tasks", help="list local durable tasks without connecting")
    inventory.add_argument("--box")
    inventory.add_argument("--repo")
    inventory.add_argument("--state")
    inventory.add_argument("--limit", type=int, default=20)
    inventory.add_argument("--json", action="store_true")
    commands.add_parser("task-discard", help="permanently discard an undelivered task").add_argument("task")
    cancel = commands.add_parser("task-cancel", help="cancel an accepted durable task")
    cancel.add_argument("task")
    cancel.add_argument("--timeout", type=float, default=30, metavar="S")
    task = commands.add_parser("task", help="read structured original task status")
    task.add_argument("task")
    task.add_argument("--wait", action="store_true")
    task.add_argument("--timeout", type=float, default=3600)
    log = commands.add_parser("task-log", help="collect original task logs with a durable byte cursor")
    log.add_argument("task")
    fetch = commands.add_parser("task-fetch", help="fetch original staged task outputs")
    fetch.add_argument("task")
    fetch.add_argument("dest", nargs="?", default=".")
    fetch.add_argument("--force", action="store_true")


def submit_task(args: argparse.Namespace, command: list[str]) -> int:
    from rbox.config import load
    from rbox.scheduling import repo_key
    from rbox.tasks import snapshot
    from rbox.wake import wake
    boxes = {box.name: box for box in load()}
    if args.box not in boxes:
        raise ValueError("submit requires a configured box name")
    box = boxes[args.box]
    if box.exclude_repos:
        box.require_repo(repo_key(args.local))
    wake(box, "submit")
    print(snapshot.create(box, args.local, command, env=args.env,
                          jobs_count=args.jobs, untracked=args.untracked,
                          cache_ttl=args.cache_ttl, outputs=tuple(args.output)), flush=True)
    return 0


def dispatch(args: argparse.Namespace, command: list[str]) -> int:
    from rbox.jobs import LockTimeout
    from rbox.tasks import client, snapshot
    if args.action in ("usage", "task-cancel"):
        from rbox.task_cancel import special
        return special(args)
    if args.action in ("tasks", "task-discard"):
        from rbox import task_admin
        database = snapshot.journal()
        if args.action == "task-discard":
            print(json.dumps(task_admin.discard(database, args.task).receipt(), sort_keys=True))
        else:
            records = task_admin.inventory(database, box=args.box, repo=args.repo,
                                           state=args.state, limit=args.limit)
            task_admin.print_inventory(records, args.json)
        return 0
    if args.action == "submit":
        return submit_task(args, command)
    wake_task(args)
    if args.action == "resume":
        try:
            receipt = client.resume(args.task, args.box, args.lock_timeout)
        except LockTimeout:
            raise
        except (OSError, RuntimeError) as error:
            if not client.transient(error):
                raise
            print(getattr(error, "delivery_message",
                          "rbox: delivery unconfirmed; original task retained; use resume with the same id"),
                  file=sys.stderr)
            return 75
        print(json.dumps(receipt, sort_keys=True))
        return 0
    if args.action == "task-log":
        from rbox.task_logs import print_log
        return print_log(args.task)
    if args.action == "task-fetch":
        from rbox.task_outputs.download import fetch
        return fetch(args.task, args.dest, force=args.force)
    return show_task(args)


def show_task(args: argparse.Namespace) -> int:
    from rbox.tasks import client
    receipt, code = client.observe(args.task, args.wait, args.timeout)
    if receipt.get("attempt_change"):
        print(receipt["attempt_change"], file=sys.stderr)
    print(json.dumps(receipt, sort_keys=True))
    return code


def wake_task(args: argparse.Namespace) -> None:
    from rbox.config import load
    from rbox.tasks.snapshot import journal
    from rbox.wake import wake
    # Best-effort: config or journal errors belong to the command itself, never to wake lookup.
    try:
        boxes = [box for box in load() if box.wake is not None or box.devin is not None
                 or (args.action == "resume" and box.exclude_repos)]
        if not boxes:
            return
        record = journal().get(args.task)
        if args.action == "task-log" and record.state == "DISCARDED":
            return
    except (OSError, ValueError, KeyError, RuntimeError):
        return
    from rbox.tasks.model import COMPLETED
    name = args.box if args.action == "resume" and args.box is not None else record.spec.box
    box = next((box for box in boxes if box.name == name), None)
    # A Devin wake costs session time: a completed task's status and resume answer locally.
    local = args.action in ("task", "resume") and record.state in COMPLETED
    if box is not None:
        if args.action == "resume" and not local:
            box.require_repo(record.spec.repo)
        if box.wake is not None or (box.devin is not None and not local):
            wake(box, args.action)
