# Adapt Linux stat/date/flock interfaces for macOS fake-tree tests.
# Invoked through temporary executable copies; depends only on stdlib.
import datetime
import fcntl
import os
import sys
import time
from pathlib import Path


def acquired(descriptor: int) -> None:
    # Darwin has no procfs: record successful test flock acquisitions, not open descriptors.
    if sys.platform == "darwin" and descriptor == 6:
        Path(os.environ["HOME"], f"flock-owner-{os.getppid()}").touch()


def main() -> int:
    name = Path(sys.argv[0]).name
    if name == "stat":
        for path in sys.argv[sys.argv.index("--") + 1:]:
            print(int(os.lstat(path).st_mtime))
        return 0
    if name == "date":
        if sys.argv[-1] == "+%s":
            print(int(time.time()))
        else:
            stamp = int(sys.argv[sys.argv.index("-d") + 1].removeprefix("@"))
            print(datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).strftime("%Y-%m-%d"))
        return 0
    options = sys.argv[1:]
    timeout = float(options[options.index("-w") + 1]) if "-w" in options else 0
    deadline = time.monotonic() + timeout
    mode = fcntl.LOCK_SH if "-s" in options else fcntl.LOCK_EX
    if "-x" in options and "-w" not in options and "-n" not in options:
        fcntl.flock(int(options[-1]), mode)
        return 0
    while True:
        try:
            fcntl.flock(int(options[-1]), mode | fcntl.LOCK_NB)
            acquired(int(options[-1]))
            return 0
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return int(options[options.index("-E") + 1]) if "-E" in options else 1
            time.sleep(0.01)


raise SystemExit(main())
