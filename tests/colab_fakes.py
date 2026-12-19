# Hermetic Colab and SSH executable fixtures; no vendor account is contacted.
# Logs argv and simulates runtime allocation and a single shared SSH master.
import json
import os
import sys
from pathlib import Path

from rbox import config

FAKE = '''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ["COLAB_FAKE_ROOT"])
with (root / "calls").open("a") as log:
    log.write(json.dumps([Path(sys.argv[0]).name, *args]) + "\\n")
program = Path(sys.argv[0]).name
if program == "colab cli":
    if (root / "cli-fail").exists():
        print("private-response", file=sys.stderr)
        sys.exit(1)
    state = Path(args[1])
    if "--proxy-mode" in args:
        assert sys.stdin.buffer.read() == b""
        print("discarded bridge stdout")
        sys.stderr.write((root / "bridge-error").read_text())
        sys.exit(1)
    if "new" in args:
        state.write_text(json.dumps({args[-1]: {"endpoint": "runtime-one"}}))
    if "stop" in args and not (root / "stop-ignored").exists():
        sessions = json.loads(state.read_text())
        sessions.pop(args[-1], None)
        state.write_text(json.dumps(sessions))
elif program == "ssh-keygen":
    Path(args[-1]).touch(mode=0o600)
elif program == "ssh":
    master = root / "master"
    if "-O" in args:
        if "exit" in args:
            master.unlink(missing_ok=True)
        sys.exit(0 if master.exists() else 1)
    if "-fN" in args:
        countdown = root / "master-fail-times"
        if countdown.exists():
            left = int(countdown.read_text())
            countdown.write_text(str(left - 1))
            if left > 0:
                print("kex_exchange_identification: Connection closed", file=sys.stderr)
                sys.exit(255)
        if (root / "master-fail").exists():
            proxy = next(arg.split("=", 1)[1] for arg in args
                         if arg.startswith("ProxyCommand="))
            subprocess.run(proxy.replace("%%", "%"), shell=True,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            sys.exit(255)
        master.touch()
    elif (root / "die").exists() or (root / "die-always").exists():
        if (root / "execute-shell").exists():
            subprocess.run(["bash", "-c", args[-1]], check=True)
        (root / "die").unlink(missing_ok=True)
        master.unlink(missing_ok=True)
        sys.exit(255)
    elif (root / "exit255").exists():
        sys.exit(255)
    elif (root / "execute-shell").exists():
        sys.exit(subprocess.run(["bash", "-c", args[-1]]).returncode)
    else:
        sys.stdout.buffer.write(sys.stdin.buffer.read())
elif program == "sudo":
    assert args[:6] == ["-n", "-u", "builder", "-H", "bash", "-c"], args
    os.environ.update(HOME=str(root / "build-home"), USER="builder")
    sys.exit(subprocess.run(args[4:]).returncode)
elif program == "id":
    assert args == ["-u", "builder"], args
'''


def install(root: Path) -> Path:
    binaries = root / "bin with spaces"
    binaries.mkdir()
    for name in ("colab cli", "ssh", "ssh-keygen", "sudo", "id"):
        path = binaries / name
        path.write_text(FAKE.replace("#!/usr/bin/env python3", f"#!{sys.executable}"))
        path.chmod(0o700)
    config.config_path().write_text(
        f'[colab]\ncli={json.dumps(str(binaries / "colab cli"))}\n'
        '[[box]]\nname="box-e"\nvia="colab"\nmachine="rbox-box-e"\n')
    return binaries


def calls(root: Path, program: str) -> list[list[str]]:
    path = root / "calls"
    rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return [row[1:] for row in rows if row[0] == program]


def runtime(box: config.Box) -> None:
    from rbox.colab import session
    (session.directory(box.name) / "sessions.json").write_text(
        json.dumps({box.machine: {"endpoint": "runtime-one"}}))
