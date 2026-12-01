# SSH argv for an instabox box: a dedicated key, a cached short-lived certificate, a CA pin.
# Exports peer, ssh_argv and admin_command; depends on the API client, runner and state paths.
import fcntl
import json
import os
import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path

from rbox import runner
from rbox.config import state_dir
from rbox.instabox.api import Certificate, Client, Machine
from rbox.resolver import Peer

RENEW_MARGIN = timedelta(minutes=15)


def peer(name: str, machine: Machine) -> Peer:
    """A configured box name resolved through the API; identity survives renames, not recreation."""
    return Peer((machine.id, machine.created.isoformat()), name, "gateway", "-", machine.online,
                machine.created, True, "gateway", via="instabox")


def directory(name: str) -> Path:
    path = state_dir() / "instabox" / name
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def write_private(path: Path, data: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def identity(home: Path) -> Path:
    key = home / "id_ed25519"
    if not key.exists():
        runner.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "rbox-instabox",
                    "-f", str(key)]).check()
    return key


def cached(home: Path, machine: str) -> dict[str, object] | None:
    try:
        raw = json.loads((home / "certificate.json").read_text())
        expires = datetime.fromisoformat(str(raw["expires"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    fresh = expires - RENEW_MARGIN > datetime.now(timezone.utc)
    return raw if fresh and raw.get("machine") == machine else None


def store(home: Path, cert: Certificate) -> dict[str, object]:
    write_private(home / "id_ed25519-cert.pub", cert.certificate + "\n")
    # Trust only the gateway CA for this exact host and port; nothing is accepted on first use.
    write_private(home / "known_hosts", f"@cert-authority [{cert.host}]:{cert.port} {cert.ca_key}\n")
    record: dict[str, object] = {"machine": cert.username, "host": cert.host, "port": cert.port,
                                 "expires": cert.expires.isoformat()}
    write_private(home / "certificate.json", json.dumps(record))
    return record


def ssh_argv(name: str, machine: str, client: Client, *, connect_timeout: int = 10) -> list[str]:
    home = directory(name)
    with (home / "certificate.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        key = identity(home)
        record = cached(home, machine)
        if record is None:
            public = (home / "id_ed25519.pub").read_text().strip()
            record = store(home, client.certificate(machine, public))
    return ["ssh", "-F", "/dev/null", "-p", str(record["port"]),
            "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}",
            "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "ForwardAgent=no",
            "-o", "ForwardX11=no", "-o", "ClearAllForwardings=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={home / 'known_hosts'}",
            "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
            "-i", str(key), "-o", f"CertificateFile={home / 'id_ed25519-cert.pub'}",
            f"{machine}@{record['host']}"]


def admin_command(command: str) -> str:
    """The gateway logs in as one account; admin work runs through passwordless sudo on it."""
    return "sudo -n -i" if not command else f"sudo -n -H bash -c {shlex.quote(command)}"
