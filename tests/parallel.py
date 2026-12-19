#!/usr/bin/env python3
# Run test modules in parallel processes, each under a time limit, slowest-known first.
# Usage: python3 tests/parallel.py [-j N] [--timeout S] [MODULE ...]; exits 1 on any failure.
# Keeps per-module durations in the user cache so the longest modules start first next time.
import argparse
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# unittest exits 5 when a module holds only helpers ("NO TESTS RAN").
NO_TESTS = 5
SHOWN = 10


def timings_path() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "rbox" / "test-timings.json"


def load_timings() -> dict[str, float]:
    try:
        value = json.loads(timings_path().read_text())
    except (OSError, ValueError):
        return {}
    return {key: item for key, item in value.items() if type(item) in (int, float)} \
        if isinstance(value, dict) else {}


def save_timings(timings: dict[str, float]) -> None:
    path = timings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{os.getpid()}")
    temporary.write_text(json.dumps(timings, sort_keys=True))
    temporary.replace(path)


def modules(names: list[str]) -> list[str]:
    found = sorted(path.name for path in (ROOT / "tests").glob("test_*.py"))
    if not names:
        return found
    wanted = [name if name.endswith(".py") else f"{name}.py" for name in names]
    missing = [name for name in wanted if name not in found]
    if missing:
        raise SystemExit(f"unknown test modules: {', '.join(missing)}")
    return wanted


def run(module: str, limit: float) -> tuple[str, float, str, str]:
    started = time.monotonic()
    argv = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", module]
    try:
        result = subprocess.run(argv, cwd=ROOT, capture_output=True, timeout=limit)
    except subprocess.TimeoutExpired as error:
        output = (error.stderr or b"").decode(errors="replace")
        return module, time.monotonic() - started, "TIMEOUT", output
    status = "ok" if result.returncode in (0, NO_TESTS) else "FAIL"
    return module, time.monotonic() - started, status, result.stderr.decode(errors="replace")


def main() -> int:
    parser = argparse.ArgumentParser(prog="tests/parallel.py")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument("--timeout", type=float, default=300.0, help="seconds per module")
    parser.add_argument("module", nargs="*", help="test module names; default: all")
    args = parser.parse_args()
    timings = load_timings()
    chosen = sorted(modules(args.module), key=lambda name: -timings.get(name, float("inf")))
    started = time.monotonic()
    with ThreadPoolExecutor(max(1, args.jobs)) as pool:
        results = list(pool.map(lambda name: run(name, args.timeout), chosen))
    failed = [result for result in results if result[2] != "ok"]
    for module, _, status, output in failed:
        print(f"===== {status} {module}\n{output.rstrip()}\n", file=sys.stderr)
    timings.update({module: round(duration, 2) for module, duration, status, _ in results
                    if status == "ok"})
    save_timings(timings)
    print("slowest: " + ", ".join(f"{module} {duration:.0f}s" for module, duration, _, _ in
                                   sorted(results, key=lambda item: -item[1])[:SHOWN]))
    print(f"{len(results) - len(failed)}/{len(results)} modules ok in "
          f"{time.monotonic() - started:.0f}s with {args.jobs} jobs"
          + (f"; failed: {', '.join(module for module, *_ in failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
