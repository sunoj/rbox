# Private Colab session storage and read-only provider discovery.
# CLI output is never surfaced: session files contain vendor proxy tokens.
import fcntl
import json
import re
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


def invoke(home: Path, args: list[str], timeout: float = 120) -> None:
    try:
        result = runner.run(cli(home) + args, timeout=timeout)
    except (OSError, RuntimeError):
        raise RuntimeError("Colab CLI request failed") from None
    if result.code:
        raise RuntimeError("Colab CLI request failed")


def allocate(home: Path, box: Box) -> None:
    """Create the box's runtime. A GPU allocation measured 98 s (2026-11-30), close to the 120 s that
    every other CLI call gets, so allocation alone waits up to 600 s."""
    invoke(home, ["new", *box.accelerator, "-s", box.machine], timeout=600)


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
