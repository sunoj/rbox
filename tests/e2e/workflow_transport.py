# Isolated synthetic transport and unprivileged administration fakes for workflow tests.
# Exports install; generates stdlib executables without consulting host configuration.
import os
import json
import shlex
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from rbox import admin, config, ensure


def install(root: Path, tools: Path, box_home: Path, environment: dict[str, str]) -> None:
    environment[admin.OVERRIDE] = str(tools)
    fixture = root / "tests/fixtures/tailscale-status.json"
    script = f'''#!{sys.executable}
# Synthetic Tailscale boundary for remote E2E tests only.
# Executes remote shell scripts inside an isolated home as the build user.
import os, sys, tempfile
from pathlib import Path
sys.path.insert(0, {str(root)!r})
from rbox import runner
args = sys.argv[1:]
if args == ["status", "--json"]:
    sys.stdout.buffer.write(Path({str(fixture)!r}).read_bytes())
elif args == ["ssh", "--help"]:
    pass
elif args[:1] == ["ssh"]:
    while args[2:3] == ["-o"]:
        del args[2:4]
    # Synthetic boxes cannot install packages or change host ownership after a reset.
    if args[2] == "bash -s 2>&1":
        sys.stderr.write("Run ensure first: synthetic bootstrap unavailable\\n")
        raise SystemExit(1)
    environment = dict(os.environ, HOME={str(box_home)!r})
    with tempfile.TemporaryDirectory() as temporary:
        command = Path(temporary) / "command.sh"
        command.write_text(args[2])
        result = runner.run(["bash", str(command)], data=sys.stdin.buffer.read(),
                            env=environment, timeout=300)
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    raise SystemExit(result.code)
else:
    raise SystemExit(2)
'''
    executable = tools / "tailscale"
    executable.write_text(script)
    executable.chmod(0o700)
    install_admin(root, tools, box_home)
    with patch.dict(os.environ, {admin.OVERRIDE: str(tools)}):
        expected = ensure.stamp(config.Box(config.BoxName("box-a")))
    (box_home / ".rbox/stamp").write_text(expected)


def install_admin(root: Path, tools: Path, box_home: Path) -> None:
    bodies = {
        "getent": f"printf '%s\\n' {shlex.quote(f'builder:x:1000:1000::{box_home}:/bin/bash')}\n",
        "id": 'if [ "$#" = 1 ]; then echo 0; else echo 1000; fi\n',
        "runuser": 'test "$1" = -u && test "$2" = builder && test "$3" = -- || exit 2\n'
                   'shift 3\nexec "$@"\n',
    }
    for name, body in bodies.items():
        path = tools / name
        path.write_text("#!/bin/sh\n# Synthetic administration for the isolated build home.\n" + body)
        path.chmod(0o700)
    launcher = tools / "setsid"
    launcher.write_text(f'''#!{sys.executable}
# Track only this fixture's detached reclamation process for teardown.
# Linux process identity prevents signalling a recycled PID.
import json, os, sys
from pathlib import Path
sys.path.insert(0, {str(root)!r})
from rbox.tasks.files import boot_id, process_start
os.setsid()
pid = os.getpid()
record = {{"pid": pid, "boot": boot_id(), "start": process_start(pid)}}
Path({str(box_home / '.rbox/synthetic-gc.json')!r}).write_text(json.dumps(record))
os.execvp(sys.argv[1], sys.argv[1:])
''')
    launcher.chmod(0o700)


def waitfor(predicate: Callable[[], bool], timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("fixture condition did not become true")
        threading.Event().wait(1)


def held_command(box_home: Path, name: str, before: str, after: str) -> tuple[list[str], Path]:
    release = box_home / (name + "-release")
    source = box_home / (name + ".sh")
    source.write_text(f'''#!/bin/sh
# Fixture job waits for an explicit release instead of a wall-clock delay.
# The marker lets the test observe a running command on a loaded host.
set -eu
{before}
touch "$HOME/{name}-started"
while [ ! -e "$HOME/{name}-release" ]; do sleep 1; done
{after}
''')
    return ["sh", str(source)], release
