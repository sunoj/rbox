# Runner argv and privilege boundaries for the Simular local bridge.
# Exports argv and command; no credential is embedded in argv or remote scripts.
import shlex
import sys
from pathlib import Path

from rbox.config import Box
from rbox.simular.settings import check_cli, load


def argv(box: Box, *, admin: bool = False) -> list[str]:
    settings = load()
    node = check_cli(settings)
    return [sys.executable, str(Path(__file__).with_name("bridge.py").resolve()),
            node, str(settings.cli), str(settings.key), box.machine, box.user, box.name,
            "admin" if admin else "build"]


def command(line: str, user: str, name: str, *, admin: bool = False) -> str:
    if user in ("user", "root"):
        raise ValueError("simular requires a dedicated build user other than user or root")
    if admin:
        return "sudo -n -H bash -c " + shlex.quote(line or "exec bash -l")
    message = f"build user {user} is missing; run rbox ensure {name}"
    check = f"id -u {shlex.quote(user)} >/dev/null 2>&1 || {{ printf '%s\\n' {shlex.quote(message)} >&2; exit 1; }}; "
    return (check + f"sudo -n -u {shlex.quote(user)} -H bash -c " +
            shlex.quote('cd -- "$HOME" || exit $?; ' + (line or "exec bash -l")))
