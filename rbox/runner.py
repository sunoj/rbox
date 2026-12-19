# Single subprocess boundary with bounded execution and process cleanup.
# Exports run, Result and CommandTimeout; depends only on the standard library.
import os
import math
import signal
import socket
import subprocess
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from rbox.slots.streams import buffered, notices
from pathlib import Path
from typing import BinaryIO

DEFAULT_TIMEOUT = 30.0
# One ssh round trip over a relayed (DERP) tailnet path: measured 4–26 s with spikes past 30 s.
# Remote control commands get this budget; local commands keep DEFAULT_TIMEOUT.
REMOTE_TIMEOUT = 120.0
# Maximum per-poll budget; task waits also reserve half their remaining window for retries.
POLL_TIMEOUT = 60.0


def stream(argv: list[str], transport: socket.socket) -> subprocess.Popen[bytes]:
    return subprocess.Popen(argv, stdin=transport, stdout=transport, stderr=subprocess.DEVNULL,
                            start_new_session=True, close_fds=True)


@dataclass(frozen=True)
class Result:
    code: int
    stdout: bytes = b""
    stderr: bytes = b""

    def check(self) -> "Result":
        if self.code:
            raise RuntimeError(self.stderr.decode(errors="replace").strip()
                               or f"Command exited {self.code}")
        return self


class CommandTimeout(RuntimeError):
    def __init__(self, program: str, timeout: float, result: Result) -> None:
        super().__init__(f"Command timed out after {timeout:g}s: {program}")
        self.result = result


def run(argv: list[str], *, data: bytes | None = None,
        timeout: float = DEFAULT_TIMEOUT, cwd: Path | None = None,
        interactive: bool = False, env: dict[str, str] | None = None) -> Result:
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Subprocess timeout must be positive")
    with ExitStack() as stack:
        errors = (stack.enter_context(tempfile.TemporaryFile())
                  if data and b"waiting for lock" in data else None)
        if errors is not None:
            stack.enter_context(notices(errors))
        return run_process(argv, data=data, timeout=timeout, cwd=cwd, interactive=interactive,
                           env=env, errors=errors)


def run_process(argv: list[str], *, data: bytes | None, timeout: float, cwd: Path | None,
                interactive: bool, env: dict[str, str] | None, errors: BinaryIO | None) -> Result:
    try:
        process = subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=not interactive,
                                   stdin=None if interactive else subprocess.PIPE,
                                   stdout=None if interactive else subprocess.PIPE,
                                   stderr=(None if interactive else errors
                                           if errors is not None else subprocess.PIPE))
    except OSError as error:
        error.request_sent = False
        raise
    with process as process:
        try:
            stdout, stderr = process.communicate(data, timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            if interactive:
                process.terminate()
            else:
                os.killpg(process.pid, signal.SIGTERM)
            try:
                stdout, stderr = process.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                if interactive:
                    process.kill()
                else:
                    os.killpg(process.pid, signal.SIGKILL)
                stdout, stderr = process.communicate()
            if isinstance(error, KeyboardInterrupt):
                raise
            raise CommandTimeout(argv[0], timeout,
                                 Result(process.returncode, stdout or b"",
                                        error_output(errors, stderr))) from error
        return Result(process.returncode, stdout or b"", error_output(errors, stderr))


def error_output(stream: BinaryIO | None, data: bytes | None) -> bytes:
    if stream is None:
        return data or b""
    stream.seek(0)
    return buffered(stream.read())


# Seconds a group that refused a signal gets to finish exiting.
EXIT_GRACE = 1.0


def signal_group(process: subprocess.Popen[bytes], number: signal.Signals) -> None:
    try:
        os.killpg(process.pid, number)
    except ProcessLookupError:
        pass
    except PermissionError as error:
        # macOS answers EPERM, not ESRCH, while the group's members are exiting or exited but
        # unreaped; only a member still alive after a short grace is a real refusal.
        try:
            process.wait(timeout=EXIT_GRACE)
        except subprocess.TimeoutExpired:
            raise error from None


def stop(processes: list[subprocess.Popen[bytes]]) -> None:
    deadline = time.monotonic() + 1
    for process in processes:
        signal_group(process, signal.SIGTERM)
    for process in processes:
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
    # A leader may exit while descendants still hold pipes. Kill any surviving
    # group, even when its direct child has already been reaped.
    for process in processes:
        signal_group(process, signal.SIGKILL)
    for process in processes:
        process.wait()


def spawn(argv: list[str], *, output: Path, env: dict[str, str] | None = None,
          output_stream: BinaryIO | None = None) -> subprocess.Popen[bytes]:
    """Start a detached subprocess with no inherited transport streams."""
    if output_stream is not None:
        return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=output_stream,
                                stderr=output_stream, start_new_session=True, close_fds=True)
    with output.open("ab") as stream:
        return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=stream,
                                stderr=stream, start_new_session=True, close_fds=True)


def pipeline(commands: list[list[str]], *, timeout: float = 300,
             cwd: Path | None = None, env: dict[str, str] | None = None,
             output: Path | None = None, data: bytes | None = None) -> Result:
    if not commands or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Pipeline needs commands and a positive timeout")
    processes: list[subprocess.Popen[bytes]] = []
    deadline = time.monotonic() + timeout
    with ExitStack() as stack:
        errors = [stack.enter_context(tempfile.TemporaryFile()) for _ in commands]
        if data and b"waiting for lock" in data:
            for stream in errors:
                stack.enter_context(notices(stream))
        destination = stack.enter_context(output.open("wb") if output else tempfile.TemporaryFile())
        source = stack.enter_context(tempfile.TemporaryFile())
        if data is not None:
            source.write(data)
            source.seek(0)
        previous = None
        try:
            for index, command in enumerate(commands):
                process = subprocess.Popen(
                    command, cwd=cwd, env=env, start_new_session=True,
                    stdin=previous if previous is not None else (source if data is not None
                                                                else subprocess.DEVNULL),
                    stdout=destination.fileno() if index == len(commands) - 1 else subprocess.PIPE,
                    stderr=errors[index])
                processes.append(process)
                if previous is not None:
                    previous.close()
                previous = process.stdout
            for process in reversed(processes):
                process.wait(timeout=max(0.001, deadline - time.monotonic()))
        except (OSError, subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            stop(processes)
            if isinstance(error, subprocess.TimeoutExpired):
                result = pipeline_result(processes, errors, destination, output, data)
                raise CommandTimeout(" | ".join(command[0] for command in commands),
                                     timeout, result) from error
            raise
        finally:
            if previous is not None:
                previous.close()
        return pipeline_result(processes, errors, destination, output, data)


def pipeline_result(processes: list[subprocess.Popen[bytes]], errors: list[BinaryIO],
                    destination: BinaryIO, output: Path | None, data: bytes | None) -> Result:
    stderr = b""
    for stream in errors:
        stream.seek(0)
        stderr += buffered(stream.read()) if data and b"waiting for lock" in data else stream.read()
    destination.seek(0)
    code = next((p.returncode for p in processes if p.returncode), 0)
    return Result(code, b"" if output else destination.read(), stderr)
