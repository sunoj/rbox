# Private Colab session storage and read-only provider discovery.
# CLI output is never surfaced: session files contain vendor proxy tokens; failures keep it private.
import fcntl
import json
import os
import re
import time
from contextlib import contextmanager
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from rbox import runner
from rbox.config import Box, state_dir
from rbox.colab.settings import check_cli, load
from rbox.resolver import Peer


def directory(name: str) -> Path:
    path = state_dir() / "colab" / name
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


@contextmanager
def locked(name: str) -> Iterator[Path]:
    home = directory(name)
    with (home / "session.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield home


def cli(home: Path) -> list[str]:
    return [str(check_cli(load())), "--config", str(home / "sessions.json")]


def private(path: Path, data: bytes) -> None:
    """Keeps vendor output for local diagnosis only: mode 0600, replaced on every failure."""
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as file:
        os.fchmod(file.fileno(), 0o600)
        file.write(data[-64 * 1024:])


def invoke(home: Path, args: list[str], timeout: float = 120) -> None:
    """Failures name the CLI call and a fixed classification; vendor text stays in cli.err."""
    argv = cli(home) + args
    try:
        result = runner.run(argv, timeout=timeout)
    except runner.CommandTimeout as error:
        private(home / "cli.err", error.result.stderr)
        raise RuntimeError(f"Colab CLI {args[0]} timed out after {timeout:g}s") from None
    except (OSError, RuntimeError):
        raise RuntimeError(f"Colab CLI {args[0]} could not run") from None
    if result.code:
        private(home / "cli.err", result.stderr)
        status = re.search(rb"\(HTTP ([1-5][0-9][0-9])\)", result.stderr[-64 * 1024:])
        reason = f"exit code {result.code}" + (f", HTTP {status[1].decode()}" if status else "")
        raise RuntimeError(f"Colab CLI {args[0]} failed ({reason}); details in {home / 'cli.err'}")


def allocate(home: Path, box: Box) -> None:
    """Create the box's runtime. A GPU allocation measured 98 s (2026-11-30), close to the 120 s that
    every other CLI call gets, so allocation alone waits up to 600 s."""
    invoke(home, ["new", *box.accelerator, "-s", box.machine], timeout=600)
    (home / "allocated").write_text(f"{time.time()} {endpoint(home, box.machine)}\n")


def allocated_at(home: Path, runtime: str) -> float | None:
    """When ensure allocated this runtime; None for another runtime, no record or a future time."""
    try:
        at, recorded = (home / "allocated").read_text().split()
        value = float(at)
    except (OSError, ValueError):
        return None
    return value if recorded == runtime and value <= time.time() else None


def endpoint(home: Path, machine: str) -> str:
    try:
        path = home / "sessions.json"
        raw = json.loads(path.read_text()) if path.exists() else {}
        record = raw.get(machine)
        if record is None:
            return ""
        value = record["endpoint"]
        if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*", value):
            raise ValueError
        return value
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise RuntimeError("Invalid Colab session state") from None


def peer(box: Box) -> Peer:
    with locked(box.name) as home:
        invoke(home, ["sessions"])
        ident = endpoint(home, box.machine)
    return Peer((ident, ""), box.name, "colab", "-", True,
                datetime.fromtimestamp(0, timezone.utc), True,
                "colab" if ident else "absent", via="colab")
