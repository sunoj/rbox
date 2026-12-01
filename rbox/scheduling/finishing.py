# Process-use checks for confined checkout removal.
# Embedded alongside records; uses only stdlib filesystem and procfs access.
from pathlib import Path
import os


def processes_use(directory: Path, proc: Path = Path("/proc"), lock: Path | None = None) -> bool:
    # /proc/<pid>/{cwd,fd/*} resolve fully; so must the paths they are compared with.
    directory = directory.resolve()
    lock = lock.resolve() if lock is not None else None
    for process in proc.glob("[0-9]*"):
        if process.name in (str(os.getpid()), str(os.getppid())):
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            if lock is not None and (process / "fd/9").resolve() == lock:
                return True
            used = (process / "cwd").resolve(strict=True)
            if used == directory or directory in used.parents:
                return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


