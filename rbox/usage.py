# Summarize durable command accounting from the local journal without contacting boxes.
# Missing measurements remain unknown; filters use local submission timestamps.
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import time
from pathlib import Path
from contextlib import closing
from typing import TypedDict

from rbox.config import parse_cache_ttl, state_dir
from rbox.observation_state import measurements
from rbox.scheduling import repo_key
from rbox.tasks.model import TERMINAL


class Summary(TypedDict):
    box: str
    task_count_by_state: dict[str, int]
    measured_tasks: int
    elapsed_total_s: float | None
    elapsed_median_s: float | None
    cpu_total_s: float | None
    max_rss_kib: int | None


def summarize(path: Path, *, box: str | None = None, repo: str | None = None,
              since: float | None = None) -> list[Summary]:
    if not path.exists():
        return []
    groups: dict[str, list[sqlite3.Row]] = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        for row in connection.execute("SELECT * FROM tasks"):
            spec = json.loads(row["spec"])
            if ((box is not None and spec["box"] != box)
                    or (repo is not None and spec["repo"] != repo)
                    or (since is not None and (row["submitted_at"] is None or row["submitted_at"] < since))):
                continue
            if row["state"] in TERMINAL:
                groups.setdefault(spec["box"], []).append(row)
    return [aggregate(name, rows) for name, rows in sorted(groups.items())]


def aggregate(box: str, rows: list[sqlite3.Row]) -> Summary:
    counts = {state: 0 for state in sorted(TERMINAL)}
    measured: list[dict[str, int | float]] = []
    for row in rows:
        counts[row["state"]] += 1
        values = measurements(dict(row))
        if values:
            measured.append(values)
    elapsed = [value["finished_at"] - value["started_at"] for value in measured]
    return {"box": box, "task_count_by_state": counts, "measured_tasks": len(measured),
            "elapsed_total_s": sum(elapsed) if measured else None,
            "elapsed_median_s": statistics.median(elapsed) if measured else None,
            "cpu_total_s": sum(value["cpu_user_s"] + value["cpu_sys_s"] for value in measured)
            if measured else None,
            "max_rss_kib": int(max(value["max_rss_kib"] for value in measured)) if measured else None}


def add_command(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    usage = commands.add_parser("usage", help="summarize local durable task accounting")
    usage.add_argument("--box")
    usage.add_argument("--repo")
    usage.add_argument("--since", type=parse_cache_ttl, metavar="DURATION")
    usage.add_argument("--json", action="store_true")


def run(args: argparse.Namespace) -> int:
    rows = summarize(state_dir() / "tasks/tasks.sqlite", box=args.box,
                     repo=repo_key(args.repo) if args.repo else None,
                     since=time.time() - args.since if args.since is not None else None)
    if args.json:
        print(json.dumps(rows, sort_keys=True, allow_nan=False))
    else:
        print("BOX " + " ".join(sorted(TERMINAL)) + " MEASURED ELAPSED_S MEDIAN_S CPU_S MAX_RSS_KIB")
        for row in rows:
            counts = " ".join(str(row["task_count_by_state"][state]) for state in sorted(TERMINAL))
            values = [row[key] for key in
                      ("elapsed_total_s", "elapsed_median_s", "cpu_total_s", "max_rss_kib")]
            print(f"{row['box']} {counts} {row['measured_tasks']} "
                  + " ".join("-" if value is None else f"{value:g}" for value in values))
    return 0
