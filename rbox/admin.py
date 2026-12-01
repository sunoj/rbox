# Command boundary for generated bootstrap and reclamation scripts.
# Defaults preserve system commands; only synthetic child processes override the tool directory.
import os
import shlex
from pathlib import Path

SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
RUNUSER = "/usr/sbin/runuser"
OVERRIDE = "RBOX_TEST_ADMIN_BIN"


def command(name: str, default: str) -> str:
    directory = os.environ.get(OVERRIDE)
    return shlex.quote(str(Path(directory) / name)) if directory else default


def system_path() -> str:
    directory = os.environ.get(OVERRIDE)
    return shlex.quote(directory + ":" + SYSTEM_PATH) if directory else SYSTEM_PATH


def runuser(*, absolute: bool = False) -> str:
    return command("runuser", shlex.quote(RUNUSER) if absolute else "runuser")


def getent() -> str:
    return command("getent", "getent")


def root_check() -> str:
    return command("id", "id") + " -u"
