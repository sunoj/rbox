# One authenticated reachability measurement for fleet and ensure commands.
# Uses Remote's runner seam; a stderr marker separates transport from remote execution.
from __future__ import annotations

import errno
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, TypeVar, get_args

from rbox import runner

if TYPE_CHECKING:
    from rbox.remote import Remote

Discovered = TypeVar("Discovered")

Step = Literal["ok", "dns", "tailnet-offline", "tcp", "ssh-auth", "remote-command", "timeout", "unclassified",
               "cooldown", "busy"]
STEPS: tuple[str, ...] = get_args(Step)
PROVIDER_STEPS: tuple[Step, ...] = ("cooldown", "busy")
MARKER = b"rbox-reachability-command-started\n"


def age(checked_at: float | None) -> float | None:
    return None if checked_at is None else max(0.0, time.time() - checked_at)


def provider_step(error: BaseException | None) -> Step | None:
    """A provider lockout (instabox HTTP 409) names its own step, even inside a ProbeError."""
    while error is not None:
        step = getattr(error, "reachability_step", None) or getattr(error, "step", None)
        if step in PROVIDER_STEPS:
            return step
        error = error.__cause__
    return None


def provider_retry_at(error: BaseException | None) -> float | None:
    """The wall-clock time a provider lockout names for its end, if it names one."""
    while error is not None:
        retry_at = getattr(error, "retry_at", None)
        if isinstance(retry_at, float):
            return retry_at
        error = error.__cause__
    return None


def failing_step(error: BaseException, started: bool = False) -> Step:
    provider = provider_step(error)
    if provider is not None:
        return provider
    if isinstance(error, runner.CommandTimeout):
        return "timeout"
    text = str(error).lower()
    if started:
        return "remote-command"
    if isinstance(error, socket.gaierror) or any(word in text for word in (
            "no matching tailscale peer", "could not resolve hostname", "name resolution", "no such host")):
        return "dns"
    if any(word in text for word in ("not running", "offline", "backendstate")):
        return "tailnet-offline"
    if any(word in text for word in ("permission denied", "policy does not permit", "host key",
                                     "host-key", "tailscale ssh disabled")):
        return "ssh-auth"
    if isinstance(error, TimeoutError) or "timed out" in text or "context deadline exceeded" in text:
        return "timeout"
    if isinstance(error, OSError) and error.errno == errno.ETIMEDOUT:
        return "timeout"
    if isinstance(error, OSError) or any(word in text for word in (
            "connection", "refused", "unreachable", "no route", "network is unreachable", "broken pipe",
            "exited 255", "exit code 255", "simular: stream truncated",
            "simular: transport unavailable", "simular mcp request failed")):
        return "tcp"
    return "unclassified"


def discovery_step(error: BaseException) -> Step:
    provider = provider_step(error)
    if provider is not None:
        return provider
    return "tailnet-offline" if failing_step(error) == "tailnet-offline" else "dns"


class ProbeError(RuntimeError):
    def __init__(self, error: BaseException, checked_at: float, *, started: bool = False,
                 step: Step | None = None) -> None:
        self.step = step or failing_step(error, started)
        self.detail = str(error)
        self.checked_at = checked_at
        self.started = started
        phase = " during remote-command" if self.step == "timeout" and started else ""
        super().__init__(f"{self.step}{phase} (probe age {age(checked_at):.1f}s): {error}")


@dataclass(frozen=True)
class Sample:
    result: runner.Result
    checked_at: float
    started: bool

    @property
    def age_s(self) -> float:
        return age(self.checked_at) or 0.0

    def check(self) -> runner.Result:
        try:
            return self.result.check()
        except RuntimeError as error:
            failure = RuntimeError(f"exit code {self.result.code}; {error}")
            raise ProbeError(failure, self.checked_at, started=self.started) from error


def probe(remote: Remote, command: str, *, timeout: float, admin: bool = False,
          transport: list[str] | None = None) -> Sample:
    prefix = "printf '%s\\n' rbox-reachability-command-started >&2\n"
    try:
        result = (remote.execute(prefix + command, data=None, timeout=timeout, admin=admin)
                  if transport is None else runner.run(remote.command_argv(
                      prefix + command, admin=admin, transport=transport), timeout=timeout))
    except ProbeError:
        raise
    except (OSError, ValueError, RuntimeError) as error:
        started = isinstance(error, runner.CommandTimeout) and MARKER in error.result.stderr
        raise ProbeError(error, time.time(), started=started) from error
    started = MARKER in result.stderr
    cleaned = runner.Result(result.code, result.stdout, result.stderr.replace(MARKER, b""))
    return Sample(cleaned, time.time(), started)


def discover(read: Callable[[], Discovered]) -> Discovered:
    try:
        return read()
    except (OSError, ValueError, RuntimeError) as error:
        raise ProbeError(error, time.time(), step=discovery_step(error)) from error
