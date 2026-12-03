# Authenticated remote transport with identity checks and reset tracking.
# Exports Remote; depends on runner, resolver, configuration and state.
import shlex
import sys
import time
from dataclasses import replace
from pathlib import Path

from rbox import reachability, runner, exec_result
from rbox import discovery
from rbox.config import Box
from rbox.devin.wake import thawing as devin_thawing
from rbox.resolver import Peer, resolve, status, unusable, policy_denied
from rbox.state import State

COLAB_ABSENT = "absent: no Colab runtime; run rbox ensure <box>"
OFFLINE_RETRY = 60.0
OFFLINE_POLL = 5.0


class Remote:
    def __init__(self, box: Box, *, quiet: bool = False, observation: bool = False) -> None:
        self.box = box
        self.quiet = quiet
        self.observation = observation
        self.state = State(box.name)
        self.peer: Peer | None = None
        self.expected_identity: tuple[str, str] | None = None
        self.fallback: bool | None = None
        self.reset_announced = False
        self.heal_elapsed = 0.0
        self.lock_timeout: float | None = None
        self.automatic_ensure = False

    def prepare(self, deadline: float | None = None, *, admin: bool = False) -> list[str]:
        deadline = deadline or time.monotonic() + runner.REMOTE_TIMEOUT
        peers = reachability.discover(lambda: discovery.status(
            [self.box], lambda: status(min(30, self.remaining(deadline)))))
        peer, stale = reachability.discover(lambda: discovery.resolve(self.box, peers, resolve))
        identity = self.peer.identity if self.peer is not None else self.expected_identity
        if identity is not None and identity != peer.identity:
            self.state.detect(peer)
            if self.observation and self.peer is None:
                raise RuntimeError("box identity changed since acceptance; "
                                   f"run rbox ensure {self.box.name}, then query again")
            raise RuntimeError("Box identity changed during operation; retry after ensure")
        if self.box.via == "colab" and peer.path == "absent":
            raise RuntimeError(f"{self.box.name}: no Colab runtime; run rbox ensure {self.box.name}")
        self.peer = peer
        from rbox.delivery.diagnostics import step_path
        step_path(peer.path)
        if peer.cache_age is not None:
            self.state.verify_cached(peer, stale)
        reset = False if peer.cache_age is not None else self.state.detect(peer, stale)
        if not peer.online:
            self.check_offline(deadline, admin=admin)
        if reset and not self.quiet:
            self.announce_reset()
            if not admin:
                return self.prepare(deadline + self.heal(), admin=admin)
        return self.transport(peer, deadline, admin=admin)

    def transport(self, peer: Peer, deadline: float, *, admin: bool = False,
                  connect_timeout: int = 10) -> list[str]:
        if self.box.via == "colab":
            from rbox.colab.transport import ssh_argv
            return ssh_argv(self.box, connect_timeout=connect_timeout,
                            expected=peer.identity[0] or None)
        if self.box.via == "simular":
            from rbox.simular.transport import argv
            return argv(self.box, admin=admin)
        if self.box.via == "instabox":
            from rbox.instabox.transport import ssh_argv
            return ssh_argv(self.box.name, self.box.machine, discovery.client(),
                            connect_timeout=connect_timeout)
        if peer.cache_age is not None:
            from rbox.tailscale.pinned import argv
            return argv(self.box.name, self.box.admin if admin else self.box.user, peer, connect_timeout)
        if self.box.host_key == "follow" and peer.tailscale_ssh:
            from rbox.tailscale.follow import live_keys
            live = live_keys(self.box.name, peer, min(15.0, self.remaining(deadline)))
            if live is not None:
                from rbox.tailscale.pinned import argv
                return argv(self.box.name, self.box.admin if admin else self.box.user,
                            replace(peer, host_keys=live), connect_timeout)
        if self.fallback is None:
            probe = runner.run(["tailscale", "ssh", "--help"], timeout=min(30, self.remaining(deadline)))
            text = (probe.stdout + probe.stderr).decode(errors="replace").lower()
            self.fallback = probe.code != 0 and ("unknown subcommand" in text or "unknown command" in text)
            if probe.code and not self.fallback:
                probe.check()
        target = f"{self.box.admin if admin else self.box.user}@{peer.dns}"
        if not self.fallback:
            if not peer.tailscale_ssh:
                raise RuntimeError(f"{self.box.name}: {unusable(peer)}")
            options = ["-o", f"ConnectTimeout={connect_timeout}", "-o", "BatchMode=yes"]
            if connect_timeout == 5:
                return ["tailscale", "ssh", target, *options]
            return ["tailscale", "ssh", target]
        self.state.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        return ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}",
                "-o", "StrictHostKeyChecking=accept-new", "-o",
                f"UserKnownHostsFile={self.state.known_hosts}", target]

    def check_offline(self, deadline: float, *, admin: bool) -> None:
        # Right after a wake, a thawed Devin VM re-registers within ~20 s while this Mac's
        # Online flag lags minutes; every command (task observation included) waits for it.
        retry = self.box.devin is not None and devin_thawing(self.box)
        window = OFFLINE_RETRY if retry else 10
        deadline = min(deadline, time.monotonic() + window)
        assert self.peer is not None
        while True:
            try:
                argv = self.transport(self.peer, deadline, admin=admin, connect_timeout=5)
                reachability.probe(self, "true", timeout=self.remaining(deadline), transport=argv).check()
                return
            except (OSError, ValueError, RuntimeError) as error:
                if retry and deadline - time.monotonic() > OFFLINE_POLL:
                    time.sleep(OFFLINE_POLL)
                    continue
                failure = RuntimeError(f"{self.box.name}: offline (tailnet-offline)")
                raise reachability.ProbeError(failure, time.time(), step="tailnet-offline") from error

    def announce_reset(self) -> None:
        if not self.reset_announced:
            print(f"{self.box.name}: reset detected; ensuring (≈5 min)", file=sys.stderr)
            self.reset_announced = True

    def heal(self) -> float:
        from rbox.ensure import ensure
        self.check_automatic()
        started = time.monotonic()
        self.automatic_ensure = True
        try:
            with exec_result.reason_on_error("ensure_failed"):
                ensure(self, lock_timeout=self.lock_timeout)
        finally:
            self.automatic_ensure = False
        elapsed = time.monotonic() - started
        self.heal_elapsed += elapsed
        return elapsed

    def check_automatic(self) -> None:
        from rbox.tailscale.prune import automatic_safe
        if not self.box.non_tailnet:
            automatic_safe(self.box, status())

    def execute(self, command: str = "", *, data: bytes | None = None,
                timeout: float = runner.REMOTE_TIMEOUT,
                interactive: bool = False, admin: bool = False, launch: bool = False) -> runner.Result:
        first_contact = self.peer is None
        try:
            argv, budget = self.prepare_request(command, timeout, interactive, admin)
            outcome = exec_result.CURRENT.get()
            if outcome is not None and launch:
                exec_result.mark("unknown", "transport_lost")
        except (OSError, ValueError, RuntimeError) as error:
            error.request_sent = False
            raise
        deadline = time.monotonic() + budget
        with exec_result.reason_on_error("offline"):
            result = runner.run(argv, data=data, timeout=budget, interactive=interactive)
        if (not self.box.non_tailnet and first_contact and result.code and not admin and not self.quiet
                and policy_denied(result.stderr.decode(errors="replace"))
                and self.peer is not None and self.peer.cache_age is None):
            peers = status(min(30, self.remaining(deadline)))
            if self.state.detect(self.peer, peers, policy_denied=True):
                self.announce_reset()
                self.heal()
                return self.execute(command, data=data, timeout=timeout, interactive=interactive,
                                    launch=launch)
        if result.code == 255 and self.box.via == "colab":
            runner.run(argv[:argv.index("root@colab")] + ["-O", "exit", "root@colab"])
        if result.code == 0 and self.peer is not None:
            self.state.contact(self.peer)
        return result

    def prepare_request(self, command: str, timeout: float, interactive: bool,
                        admin: bool) -> tuple[list[str], float]:
        from rbox.delivery.diagnostics import preparing
        deadline = time.monotonic() + timeout
        healed = self.heal_elapsed
        with preparing(), exec_result.reason_on_error("offline"):
            argv = self.command_argv(command, deadline, interactive=interactive, admin=admin)
        deadline += self.heal_elapsed - healed
        return argv, self.remaining(deadline)

    def command_argv(self, command: str, deadline: float | None = None, *,
                     interactive: bool = False, admin: bool = False,
                     transport: list[str] | None = None) -> list[str]:
        """Build the complete command argv, including provider privilege boundaries."""
        argv = self.prepare(deadline, admin=admin) if transport is None else list(transport)
        if admin and self.box.via == "instabox" and transport is None:
            from rbox.instabox.transport import admin_command
            command = admin_command(command)
        if self.box.via == "simular" and not command and not interactive:
            command = "true"
        if self.box.via == "colab":
            from rbox.colab.transport import command as wrap
            if interactive and not command:
                argv.insert(1, "-t")
            command = wrap(command or ("" if interactive else "true"), self.box.user,
                           self.box.name, admin=admin)
        if command:
            argv += [command]
        return argv

    @staticmethod
    def remaining(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Remote operation timed out")
        return remaining

    def shell(self, command: list[str]) -> int:
        """One word is a remote shell command line, as with ssh; several words are quoted each."""
        line = command[0] if len(command) == 1 else shlex.join(command)
        return self.execute(line, interactive=True, timeout=86400).code

    def transfer(self, command: str, *, producers: list[list[str]] | None = None,
                 cwd: Path | None = None, env: dict[str, str] | None = None,
                 output: Path | None = None, timeout: float = 300,
                 data: bytes | None = None) -> runner.Result:
        deadline = time.monotonic() + timeout if self.box.via == "simular" else None
        argv = self.command_argv(command, deadline)
        result = runner.pipeline([*(producers or []), argv], cwd=cwd, env=env,
                                 output=output, timeout=timeout, data=data)
        if result.code == 255 and self.box.via == "colab":
            runner.run(argv[:argv.index("root@colab")] + ["-O", "exit", "root@colab"])
        if result.code == 0 and self.peer is not None:
            self.state.contact(self.peer)
        return result
