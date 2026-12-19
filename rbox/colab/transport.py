# Serialized OpenSSH multiplexing and Colab build-user isolation.
# Uses a dedicated key and runtime-scoped host alias; all processes use runner.
import hashlib
import os
import re
import shlex
import stat
import time
from pathlib import Path

from rbox import runner
from rbox.config import Box
from rbox.colab import session

BRIDGE_ERROR_LIMIT = 64 * 1024
# A fresh runtime reports READY before it accepts SSH (2026-11-30: one failure, fine a minute later).
WARMUP_SECONDS = 90.0
RETRY_SECONDS = 5.0
STATUS_REASONS = {
    "400": "rejected the SSH public key",
    "401": "authentication failed",
    "403": "refused the SSH request",
    "404": "does not expose an SSH endpoint",
    "502": "SSH server is unreachable",
}


def bridge_status(home: Path) -> str | None:
    try:
        with (home / "bridge.err").open("rb") as capture:
            capture.seek(0, os.SEEK_END)
            capture.seek(max(0, capture.tell() - BRIDGE_ERROR_LIMIT))
            stderr = capture.read(BRIDGE_ERROR_LIMIT)
    except OSError:
        return None
    # Only fixed classifications escape this boundary, never CLI text or response bodies.
    status = re.search(rb"\(HTTP (400|401|403|404|429|502)\)", stderr)
    return None if status is None else status[1].decode("ascii")


def master_failure(home: Path, box: Box, endpoint: str, code: int) -> str:
    value = bridge_status(home)
    if value is None:
        return f"Colab SSH master failed (ssh exit code {code}); details in {home}/bridge.err and master.err"
    prefix = f"{box.name}: Colab runtime {endpoint} "
    if value == "429":
        return (prefix + "already has an SSH session (HTTP 429). "
                "If no other client uses this box, the vendor kept a session from a dropped "
                f"connection; replace the runtime: rbox stop {box.name}, then rbox ensure {box.name}")
    return prefix + f"{STATUS_REASONS[value]} (HTTP {value})."


def master_argv(base: list[str], home: Path) -> list[str]:
    capture = home / "bridge.err"
    with os.fdopen(os.open(capture, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as file:
        os.fchmod(file.fileno(), 0o600)
    argv = base.copy()
    index = next(i for i, value in enumerate(argv) if value.startswith("ProxyCommand="))
    # OpenSSH -f hides bridge stderr; redirect within its shell command instead.
    argv[index] += " 2>>" + shlex.quote(str(capture)).replace("%", "%%")
    return argv + ["-fN", "-o", "ControlMaster=yes", "-o", "ControlPersist=600", "root@colab"]


def control_path(home: Path, endpoint: str) -> Path:
    root = Path(f"/tmp/rbox-colab-{os.getuid()}")
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("Colab control directory must be owned by this user with mode 0700")
    digest = hashlib.sha256(f"{home.resolve()}\0{endpoint}".encode()).hexdigest()[:32]
    path = root / digest
    if len(os.fsencode(path)) >= 100:
        raise ValueError("Colab ControlPath is too long")
    return path


def options(home: Path, box: Box, endpoint: str, connect_timeout: int) -> list[str]:
    key = home / "id_ed25519"
    if not key.exists():
        runner.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "rbox-colab",
                    "-f", str(key)]).check()
    proxy = shlex.join(session.cli(home) + ["ssh", "--proxy-mode", "-s", box.machine,
                                          "-i", str(key)])
    return ["ssh", "-F", "/dev/null", "-i", str(key),
            "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}",
            "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "ForwardAgent=no",
            "-o", "ForwardX11=no", "-o", "ClearAllForwardings=yes",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={shlex.quote(str(home / 'known_hosts'))}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", f"HostKeyAlias=colab-{endpoint}",
            "-o", f"ControlPath={control_path(home, endpoint)}",
            "-o", f"ProxyCommand={proxy.replace('%', '%%')}"]


def ssh_argv(box: Box, *, connect_timeout: int = 10,
             expected: str | None = None) -> list[str]:
    with session.locked(box.name) as home:
        session.invoke(home, ["sessions"])
        ident = session.endpoint(home, box.machine)
        if expected is not None and ident != expected:
            raise RuntimeError("Box identity changed during operation; retry after ensure")
        if not ident:
            raise RuntimeError(f"{box.name}: no Colab runtime; run rbox ensure {box.name}")
        base = options(home, box, ident, connect_timeout)
        if runner.run(base + ["-O", "check", "root@colab"]).code:
            start_master(home, box, ident, base)
    # A failed multiplex lookup must not open a second vendor connection.
    index = next(i for i, value in enumerate(base) if value.startswith("ProxyCommand="))
    base[index] = "ProxyCommand=false"
    return base + ["-o", "ControlMaster=no", "root@colab"]


def start_master(home: Path, box: Box, endpoint: str, base: list[str]) -> None:
    """Retries an unclassified failure while the runtime is fresh; ssh's own stderr stays private."""
    allocated = session.allocated_at(home, endpoint)
    deadline = -1.0 if allocated is None else allocated + WARMUP_SECONDS
    while True:
        try:
            result = runner.run(master_argv(base, home))
        except runner.CommandTimeout as error:
            session.private(home / "master.err", error.result.stderr)
            raise
        if not result.code:
            return
        session.private(home / "master.err", result.stderr)
        if bridge_status(home) is not None or time.time() + RETRY_SECONDS > deadline:
            raise RuntimeError(master_failure(home, box, endpoint, result.code)) from None
        time.sleep(RETRY_SECONDS)


def command(line: str, user: str, name: str, *, admin: bool = False) -> str:
    if admin:
        return line or "exec bash -l"
    if user == "root":
        raise ValueError("colab requires a dedicated non-root build user")
    message = f"build user {user} is missing; run rbox ensure {name}"
    check = f"id -u {shlex.quote(user)} >/dev/null 2>&1 || {{ printf '%s\\n' {shlex.quote(message)} >&2; exit 1; }}; "
    return (check + f"sudo -n -u {shlex.quote(user)} -H bash -c " +
            shlex.quote('cd -- "$HOME" || exit $?; ' + (line or "exec bash -l")))
