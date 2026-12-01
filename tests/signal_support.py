# Hermetic child entry points for repeated SIGTERM regression tests.
# Runs production service mains; tracing gates the wait window with private file markers.
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import FrameType, ModuleType
from typing import Callable

from process_support import waitfor

SOURCE = Path(os.environ.get("RBOX_SIGNAL_SOURCE", Path(__file__).resolve().parents[1]))
SPAWN = subprocess.Popen
sys.path.insert(0, str(SOURCE))


def arm(module: ModuleType) -> None:
    home = Path.home()
    stop = getattr(module, "STOP", None)
    wait_code = stop.wait.__func__.__code__ if stop is not None else module.pause.__code__

    def trace(frame: FrameType, event: str, arg: object) -> Callable[..., object] | None:
        if frame.f_code is not wait_code or event != "line":
            return trace
        if stop is not None:
            if frame.f_locals.get("self") is not stop:
                return trace
            acquired = stop._cond.acquire(blocking=False)
            if acquired:
                stop._cond.release()
                return trace
        elif "remaining" not in frame.f_locals:
            return trace
        sys.settrace(None)
        (home / "waiting").touch()
        if not waitfor(lambda: (home / "release").exists(), 30, 0.05):
            raise TimeoutError("Signal fixture wait gate was not released")
        return None

    sys.settrace(trace)


def child() -> None:
    home = Path.home()
    stopped = False

    def stop(number: int, frame: FrameType | None) -> None:
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    (home / "child-ready").touch()
    if not waitfor(lambda: stopped, 30, 0.05):
        raise TimeoutError("Service did not terminate its child")
    (home / "child-stopped").touch()


def spawn_child(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
    process = SPAWN([sys.executable, str(Path(__file__).resolve()), "child"], **kwargs)
    (Path.home() / "child-pid").write_text(str(process.pid))
    if not waitfor(lambda: (Path.home() / "child-ready").exists(), 30, 0.05):
        raise TimeoutError("Signal fixture child did not start")
    return process


def run_entry(operation: str) -> None:
    from rbox.tasks import worker
    from rbox.results import sender
    from rbox.launcher import supervisor
    from rbox.tasks.store import Store

    root = Path.home() / ".rbox/inbox"
    Store(root / "tasks.sqlite")
    # An empty journal keeps each service idle without launching submitted commands.
    worker.newest_runtime = lambda root: SOURCE
    if sys.platform != "linux":
        worker.service_identity = lambda *args: None
        sender.service_identity = lambda *args: None
        supervisor.service_identity = lambda *args: None
    if operation == "coordinate":
        arm(worker)
        worker.main(operation)
    elif operation == "launcher":
        supervisor.newest_runtime = lambda *args: SOURCE
        supervisor.subprocess.Popen = spawn_child
        arm(supervisor)
        supervisor.main()
    else:
        sender.runner.spawn = lambda argv, *, output, env: spawn_child(
            argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        arm(sender)
        sender.main(operation)
    (Path.home() / "returned").touch()


if __name__ == "__main__":
    if sys.argv[1:] == ["child"]:
        child()
    else:
        run_entry(sys.argv[1])
