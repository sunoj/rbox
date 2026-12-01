# Optional typed outcomes for synchronous exec callers.
# Context-local tracking records protocol events; writes use a same-directory atomic replacement.
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import tarfile
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

if TYPE_CHECKING:
    from rbox.remote import Remote
    from rbox.runner import Result


@dataclass
class Outcome:
    version: int = 1
    phase: str = "unknown"
    job: str | None = None
    command_exit: int | None = None
    reason: str = "internal_error"
    detail: str = ""


CURRENT: ContextVar[Outcome | None] = ContextVar("exec_result", default=None)


def mark(phase: str, reason: str, *, job: str | None = None,
         command_exit: int | None = None, detail: str = "") -> None:
    result = CURRENT.get()
    if result is not None:
        result.phase, result.reason = phase, reason
        result.job, result.command_exit = job, command_exit
        result.detail = " ".join(detail.splitlines())


def failure(error: BaseException) -> None:
    from rbox import jobs, peer_cache, reachability
    result = CURRENT.get()
    if result is None:
        return
    result.detail = " ".join(str(error).splitlines())
    if isinstance(error, KeyboardInterrupt):
        result.phase, result.reason = "unknown", "interrupted"
    elif isinstance(error, peer_cache.Refused):  # Not started only when no job was launched yet.
        result.phase, result.reason = ("not_started" if result.job is None else result.phase), "unreachable"
    elif not isinstance(error, (OSError, ValueError, RuntimeError, tarfile.TarError)):
        result.phase, result.reason = "unknown", "internal_error"
    elif (result.job is None and result.reason == "internal_error"
          and isinstance(error, (OSError, ValueError))):
        result.phase, result.reason = "not_started", "launch_error"
    elif result.phase == "not_started":
        if isinstance(error, jobs.LockTimeout):
            result.reason = "lock_timeout"
        elif isinstance(error, jobs.DiskRefused):
            result.reason = "disk_refused"
        elif (result.reason in ("sync_failed", "internal_error")
              and not isinstance(error, OSError)
              and reachability.failing_step(error) in ("dns", "tailnet-offline", "tcp", "timeout")):
            result.reason = "offline"



@contextmanager
def reason_on_error(reason: str) -> Iterator[None]:
    try:
        yield
    except Exception:
        result = CURRENT.get()
        if (result is not None and result.phase == "not_started"
                and result.reason not in ("stamp_mismatch", "ensure_failed")):
            result.reason = reason
        raise


def write(path: str, result: Outcome) -> bool:
    temporary: str | None = None
    try:
        destination = Path(path)
        try:
            mode = stat.S_IMODE(destination.stat().st_mode)
        except FileNotFoundError:
            mode = 0o644
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent,
                                         prefix=".rbox-result-", delete=False) as output:
            temporary = output.name
            os.fchmod(output.fileno(), mode)
            json.dump(asdict(result), output)
            output.write("\n")
        os.replace(temporary, destination)
        return True
    except Exception as error:
        print(f"rbox: cannot write result file: {error}", file=sys.stderr)
        return False
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            except OSError:
                pass


@contextmanager
def session(path: str | None) -> Iterator[bool]:
    result = Outcome() if path is not None else None
    if path is not None and not write(path, Outcome(reason="interrupted")):
        yield False
        return
    token = CURRENT.set(result)
    try:
        yield True
    except BaseException as error:
        failure(error)
        raise
    finally:
        CURRENT.reset(token)
        if path is not None and result is not None:
            write(path, result)


def launch(remote: Remote, script: str, timeout: float) -> Result:
    from rbox.runner import Result
    marker = b"rbox-launch-starting\n"
    result = remote.execute("bash -s", data=script.encode(), timeout=timeout, launch=True)
    if CURRENT.get() is None:
        return result
    started = marker in result.stdout
    if 0 < result.code < 255 and not started:
        mark("not_started", "launch_error")
    return Result(result.code, result.stdout.replace(marker, b"", 1), result.stderr)


def launch_boundary() -> str:
    return "printf 'rbox-launch-starting\\n'\n" if CURRENT.get() is not None else ""
