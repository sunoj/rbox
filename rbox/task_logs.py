# Bounded log inspection retries and retryable CLI diagnostics.
# Uses existing task transport classification and pending exit-code convention. A completed task's
# log pulled to its terminal size is marked complete and then served locally, without the box.
import sys
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import time

from rbox import runner
from rbox.remote import Remote
from rbox.tasks.files import durable_write
from rbox.tasks.model import wait_code


class LogUnavailable(RuntimeError):
    pass


def inspect_log(remote: Remote, key: str, offset: int, deadline: float) -> dict[str, object]:
    from rbox.tasks import client
    for attempt in range(3):
        remaining = deadline - time.monotonic()
        try:
            if remaining <= 0:
                raise TimeoutError("Log collection timed out")
            # As task waits do, keep half the window for retries; the last attempt takes the rest.
            raw, _ = client.inspect_and_remember(remote, key, offset,
                                                timeout=remaining if attempt == 2 else remaining / 2)
            return raw
        except (OSError, RuntimeError) as error:
            if not client.transient(error) or client.journal().get(key).state == "UNKNOWN":
                raise
            reason = client.observation_error(error)["classification"]
            if reason == "transport error" and isinstance(error, OSError):
                raise
            if attempt == 2 or time.monotonic() >= deadline:
                raise LogUnavailable(reason) from error
    raise AssertionError("Log retry attempts exhausted")


def print_log(key: str) -> int:
    from rbox.tasks import client
    try:
        data = client.collect(key)
    except LogUnavailable as error:
        print(f"log not fetched: {error}; retry rbox task-log {key}", file=sys.stderr)
        return wait_code("LOCAL_PENDING", None)
    except (OSError, ValueError) as error:
        print(f"log unavailable: {error}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(data)
    sys.stdout.flush()
    record = client.journal().get(key)
    if record.state in ("SUCCEEDED", "FAILED", "NOT_STARTED", "UNKNOWN", "CANCELLED"):
        empty = " (complete and empty)" if not data else ""
        print(f"rbox: {record.state}; exit code {record.command_exit}; "
              f"log complete with {len(data)} bytes{empty}", file=sys.stderr)
    return 0


def pushed_log(path: Path) -> bytes:
    from rbox.results.protocol import Envelope
    envelope = Envelope.decode(path.with_name("result-receipt.json").read_bytes())
    data = path.read_bytes()
    if (not envelope.complete or len(data) != envelope.size
            or hashlib.sha256(data).hexdigest() != envelope.digest):
        raise ValueError("pushed log is incomplete or corrupt")
    return data


def collect_log(key: str) -> bytes:
    from rbox.tasks import client
    record = client.journal().get(key)
    if record.state == "DISCARDED":
        raise ValueError("task was discarded before delivery; no complete log")
    path = client.task_directory(key) / "collected.log"
    with (path.parent / "collect.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if record.state in ("SUCCEEDED", "FAILED", "NOT_STARTED", "CANCELLED") and \
                path.with_name("result-receipt.json").exists():
            return pushed_log(path)
        if record.state in ("SUCCEEDED", "FAILED", "NOT_STARTED", "CANCELLED") and complete(path):
            return path.read_bytes()
        if not record.binding:
            if record.state in ("SUCCEEDED", "FAILED", "NOT_STARTED", "UNKNOWN", "CANCELLED"):
                raise ValueError("terminal log has no receipt or remote binding")
            return b""
        remote = client.remote_for(record, observation=True)
        pull_log(remote, key, path)
        client.flush_directory(path.parent)
        if client.changed_identity(remote, record):
            print(f"rbox: {client.journal().get(key).detail}", file=sys.stderr)
        return path.read_bytes()


def complete(path: Path) -> bool:
    """The pulled log matches the terminal size and digest recorded when its pull finished."""
    try:
        marker = json.loads(path.with_name("collected.complete").read_text())
        data = path.read_bytes()
    except (OSError, ValueError):
        return False
    return marker == {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def pull_log(remote: Remote, key: str, path: Path) -> None:
    expected: int | None = None
    with path.open("ab") as output:
        while True:
            offset = output.tell()
            raw = inspect_log(remote, key, offset, time.monotonic() + runner.POLL_TIMEOUT)
            if raw["state"] == "MISSING" or raw.get("log_error"):
                raise ValueError(str(raw.get("log_error") or "remote task is missing"))
            encoded = raw.get("log")
            if not isinstance(encoded, str):
                raise ValueError("Invalid task log response")
            data = base64.b64decode(encoded, validate=True)
            if raw.get("offset") != offset or raw.get("next_offset") != offset + len(data):
                raise ValueError("Invalid task log cursor")
            terminal = raw["state"] in ("SUCCEEDED", "FAILED", "NOT_STARTED", "UNKNOWN", "CANCELLED")
            size = raw.get("log_size")
            if terminal and type(size) is int:
                if expected is not None and size != expected:
                    raise ValueError("terminal log size changed")
                expected = size
            if expected is not None and (offset + len(data) > expected or
                                        (len(data) < 65536 and offset + len(data) != expected)):
                raise ValueError("terminal log is truncated")
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            if len(data) < 65536:
                break
    if expected is not None and path.stat().st_size == expected:
        data = path.read_bytes()
        marker = json.dumps({"size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        durable_write(path.with_name("collected.complete"), marker.encode())
