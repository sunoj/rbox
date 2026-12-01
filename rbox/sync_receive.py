# Idle-bounded legacy tar extraction with explicit process-group cancellation.
# Exports script; embeds stdlib receiver, shared idle reader and progress overlay.
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import FrameType

from rbox.idle_read import pump_stream
from rbox.sync_progress import Progress

SYNC_IDLE = 180.0
SYNC_OVERALL = 5400.0


def cancelled(signum: int, frame: FrameType | None) -> None:
    raise InterruptedError(f"sync cancelled by signal {signum}")


def stop(child: subprocess.Popen[bytes]) -> None:
    # Kill the whole extraction group, including gzip, then reap our direct child.
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    child.wait()


def receive(destination: str, key: str, idle: float = SYNC_IDLE,
            overall: float = SYNC_OVERALL) -> int:
    pending = 0

    def defer(signum: int, frame: FrameType | None) -> None:
        nonlocal pending
        pending = signum

    progress: Progress | None = None
    child: subprocess.Popen[bytes] | None = None
    started = time.monotonic()
    try:
        # Record cancellation until both resources have an assigned owner; do not block signals.
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, defer)
        progress = Progress(Path.home() / '.rbox', key)
        progress.update(0)
        child = subprocess.Popen(['tar', '-xzf', '-', '-C', destination],
                                 stdin=subprocess.PIPE, start_new_session=True)
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, cancelled)
        if pending:
            cancelled(pending, None)
        assert child.stdin is not None
        pump_stream(0, child.stdin.fileno(), idle, overall, progress.update)
        child.stdin.close()
        if not progress.received:
            return 1
        return child.wait(timeout=max(0.001, overall - (time.monotonic() - started)))
    except TimeoutError as error:
        return 124 if str(error) == 'sync stream idle' else 125
    except subprocess.TimeoutExpired:
        return 125
    except (OSError, InterruptedError):
        return 1
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        if child is not None:
            stop(child)
            if child.stdin is not None:
                child.stdin.close()
        if progress is not None and not progress.path.parent.is_symlink():
            progress.path.unlink(missing_ok=True)


def script(key: str, idle: float | None = None, overall: float | None = None) -> str:
    idle = SYNC_IDLE if idle is None else idle
    overall = SYNC_OVERALL if overall is None else overall
    source = Path(__file__).with_name('idle_read.py').read_text()
    source += '\n' + Path(__file__).with_name('sync_progress.py').read_text()
    receiver = Path(__file__).read_text().split('\ndef script(')[0]
    receiver = '\n'.join(line for line in receiver.splitlines() if not line.startswith('from rbox.'))
    source += '\n' + receiver + f'\nsys.exit(receive(sys.argv[1], sys.argv[2], {idle!r}, {overall!r}))\n'
    return f'''sync_idle_seconds={idle:g}
python3 -c {shlex.quote(source)} "$payload" {shlex.quote(key)} <&0 &
receiver=$!
trap 'kill -TERM "$receiver" 2>/dev/null || true; wait "$receiver" || true; exit 143' TERM HUP
trap 'kill -INT "$receiver" 2>/dev/null || true; wait "$receiver" || true; exit 130' INT
receive_code=0
wait "$receiver" || receive_code=$?
trap 'exit 143' TERM HUP
trap 'exit 130' INT
if [ "$receive_code" != 0 ]; then exit "$receive_code"; fi
'''
