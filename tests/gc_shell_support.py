# Adapt missing Linux lifecycle commands in isolated clean_support homes.
# Real detached Bash workers and fcntl locks exercise singleton ownership on macOS.
import fcntl
import shutil
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from clean_support import CleanFixture
from rbox import admin
from rbox.clean import timer

STARTUP_TIMEOUT = 30


def waitfor(predicate: Callable[[], bool], timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("fixture condition did not become true")
        threading.Event().wait(0.02)


def alive(fixture: CleanFixture) -> bool:
    with (fixture.root / "gc.run").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def mock_gc(fixture: CleanFixture) -> None:
    for name in ("mkdir", "touch", "env", "chmod", "cut", "sleep", "mv", "cmp", "cat",
                 "mktemp", "nohup", "sed"):
        executable = shutil.which(name)
        assert executable is not None
        path = fixture.bin / name
        if not path.exists():
            path.symlink_to(executable)
    fixture.tool("id", 'if [ "$#" = 1 ]; then echo 0; else echo 1; fi\n')
    fixture.tool("getent", 'printf "builder:x:1:1::%s:/bin/bash\\n" "$HOME"\n')
    fixture.tool("chown", 'printf "%s\\n" "$*" >> "$HOME/owners"\n')
    fixture.tool("install", 'mkdir -p "${@: -1}"\n')
    fixture.tool("runuser", '''printf '%s\n' "$*" >> "$HOME/runuser-calls"
shift 3
exec "$@"
''')
    path = fixture.bin / "setsid"
    path.write_text(f"#!{sys.executable}\n" + '''import os, sys, time
from pathlib import Path
home = Path(os.environ["HOME"])
assert os.environ["USER"] == os.environ["LOGNAME"] == "builder"
assert "RBOX_TEST_LEAK" not in os.environ
delay = home / "launch-delay"
if delay.exists():
    time.sleep(float(delay.read_text()))
if (home / "fork-launch").exists() and os.fork():
    sys.exit(0)
os.setsid()
# Record reclamation loops only; HiBoss node launches share this setsid stand-in.
if any(argument.endswith("/gc-loop.sh") for argument in sys.argv[1:]):
    with (home / "launches").open("a") as stream:
        stream.write(str(os.getpid()) + "\\n")
os.execvp(sys.argv[1], sys.argv[1:])
''')
    path.chmod(0o755)
    configure_gc(fixture)


def configure_gc(fixture: CleanFixture) -> None:
    original_worker = timer.worker
    original_lifecycle = timer.lifecycle

    if sys.platform == "darwin":
        adapter = fixture.home / "proc-adapter.py"
        adapter.write_text(Path(__file__).with_name("gc_proc_adapter.py").read_text())
        identity = timer.loop_identity().replace(
            'gc_refresh_proc() { gc_proc_root=/proc; }',
            'gc_refresh_proc() { gc_proc_root=$(python3 "$HOME/proc-adapter.py"); }')
        setting = patch.object(timer, "loop_identity", return_value=identity)
        setting.start()
        fixture.addCleanup(setting.stop)

    def fast_worker(box: timer.Box, *, stamp_bytes: bool = False) -> str:
        source = original_worker(box, stamp_bytes=stamp_bytes)
        source = source.replace('sleep "$((3600 + RANDOM % 901))"', 'sleep 0.05')
        source = source.replace('cd -- "$HOME"\n', 'cd -- "$HOME"\n'
                                'trap \'exec 6>&-; printf exited > "$HOME/gc-exited-$$"\' EXIT\n'
                                'export RBOX_TEST_WORKER=$$\n', 1)
        return source.replace('while :; do\n', 'while :; do\n'
                              '    [[ ! -e "$HOME/stop" ]] || exit 0\n', 1)

    def patient_lifecycle(box: timer.Box, *, stamp_bytes: bool = False) -> str:
        source = original_lifecycle(box, stamp_bytes=stamp_bytes)
        return source.replace('SECONDS + 5', f'SECONDS + {STARTUP_TIMEOUT}')

    for setting in (patch.object(admin, "RUNUSER", str(fixture.bin / "runuser")),
                    patch.object(timer, "worker", side_effect=fast_worker),
                    patch.object(timer, "lifecycle", side_effect=patient_lifecycle)):
        setting.start()
        fixture.addCleanup(setting.stop)

    def stop() -> None:
        (fixture.home / "stop").touch()
        waitfor(lambda: not alive(fixture))
        launches = fixture.home / "launches"
        if launches.exists():
            for pid in launches.read_text().splitlines():
                waitfor(lambda: (fixture.home / f"gc-exited-{pid}").exists())

    fixture.addCleanup(stop)


def short_probe(box: timer.Box) -> str:
    with patch(__name__ + ".STARTUP_TIMEOUT", 5):
        return timer.probe(box)
