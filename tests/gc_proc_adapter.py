# Snapshot real macOS gc.run descriptors and NUL-delimited argv as a test-only proc tree.
# Uses lsof and Darwin sysctl through stdlib; Linux fixtures scan the real /proc instead.
import ctypes
import os
import subprocess
import tempfile
from pathlib import Path


def arguments(pid: int) -> bytes:
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2, pid.
    size = ctypes.c_size_t()
    if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0):
        return b""
    buffer = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0):
        return b""
    count = ctypes.c_int.from_buffer(buffer).value
    raw = buffer.raw[:size.value]
    offset = raw.index(b"\0", ctypes.sizeof(ctypes.c_int)) + 1
    while offset < len(raw) and raw[offset] == 0:
        offset += 1
    return b"\0".join(raw[offset:].split(b"\0")[:count]) + b"\0"


def snapshot(home: Path) -> Path:
    root = Path(tempfile.mkdtemp(prefix="proc-", dir=home))
    lock = home / ".rbox/gc.run"
    result = subprocess.run(["/usr/sbin/lsof", "-a", "-u", str(os.getuid()), "-Fpn", str(lock)],
                            capture_output=True, timeout=30)
    for line in result.stdout.splitlines():
        if not line.startswith(b"p"):
            continue
        pid = int(line[1:])
        process = root / str(pid)
        (process / "fd").mkdir(parents=True)
        (process / "fdinfo").mkdir()
        (process / "fd/6").symlink_to(lock)
        (process / "cmdline").write_bytes(arguments(pid))
        owned = (home / f"flock-owner-{pid}").exists()
        (process / "fdinfo/6").write_text(f"lock: 1: FLOCK ADVISORY WRITE {pid}\n" if owned else "")
    return root


if __name__ == "__main__":
    print(snapshot(Path(os.environ["HOME"])))
