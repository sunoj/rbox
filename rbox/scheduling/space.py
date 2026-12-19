# Usable free space on a build host: free blocks, capped by what the free inodes can still hold.
# Exports capped, usable_bytes, inode_note, explain, SHELL and bundle; stdlib only: receivers inline
# the module, standalone cleanup scripts bundle just capped. No inode count (btrfs) means no cap.
import errno
import os
import shutil
from pathlib import Path

# The shell twin for probes that run before python3 is checked: prints the usable KiB, followed by
# the free inode count only when inodes, not blocks, set that figure. df -Pi: inodes, used, free.
SHELL = r'''rbox_disk() {
    local blocks inodes
    blocks=$(LC_ALL=C df -Pk "$1" | awk 'NR == 2 {print $3, $4}')
    [[ "$blocks" =~ ^[0-9]+\ [0-9]+$ ]] || return 1  # a failed block probe is no reading, not 0
    inodes=$(LC_ALL=C df -Pi "$1" 2>/dev/null | awk 'NR == 2 {print $2, $3, $4}') || inodes=
    awk -v blocks="$blocks" -v inodes="$inodes" 'BEGIN {
        split(blocks, b, " "); split(inodes, i, " "); usable = b[2]; capped = ""
        if (i[1] ~ /^[0-9]+$/ && i[1] > 0 && i[2] ~ /^[0-9]+$/ && i[2] > 0 && i[3] ~ /^[0-9]+$/) {
            size = b[1] / i[2]; if (size < 4) size = 4
            if (i[3] * size < usable) { usable = i[3] * size; capped = " " i[3] }
        }
        printf "%.0f%s\n", usable, capped
    }'
}
'''


def capped(free: int, path: Path) -> int:
    """Caps free bytes by what the free inodes hold at the filesystem's current average file size."""
    stats = os.statvfs(path)
    used = stats.f_files - stats.f_ffree
    if stats.f_files <= 0 or used <= 0:
        return free
    return min(free, stats.f_favail * max((stats.f_blocks - stats.f_bfree) * stats.f_frsize // used, 4096))


def usable_bytes(path: Path) -> int:
    return capped(shutil.disk_usage(path).free, path)


def inode_note(path: Path) -> str:
    """Empty unless free inodes, not free blocks, limit the usable space."""
    free = shutil.disk_usage(path).free
    if capped(free, path) >= free:
        return ""
    stats = os.statvfs(path)
    return f" ({stats.f_favail} of {stats.f_files} inodes free; {free / 1024 ** 3:.1f} GiB of blocks free)"


def explain(error: BaseException) -> str:
    """An ENOSPC message that says when the filesystem ran out of inodes, not blocks."""
    if not isinstance(error, OSError) or error.errno != errno.ENOSPC or not error.filename:
        return str(error)
    path = Path(os.fsdecode(error.filename))
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        stats = os.statvfs(path)
    except OSError:
        return str(error)
    if stats.f_files <= 0 or stats.f_favail > 0 or stats.f_bavail <= 0:
        return str(error)
    blocks = stats.f_bavail * stats.f_frsize / 1024 ** 3
    return f"{error} (no free inodes left of {stats.f_files}; {blocks:.1f} GiB of blocks are still free)"


def bundle() -> str:
    """Registers capped as rbox.scheduling.space in a standalone script, after deletion.bundle."""
    import inspect
    # Unannotated and without its docstring: the gc loop's ensure script has under 1 KiB to spare.
    body = inspect.getsource(capped).splitlines()[2:]
    source = "import os\ndef capped(free, path):\n" + "\n".join(body) + "\n"
    return ("space = types.ModuleType('rbox.scheduling.space')\n"
            "sys.modules[space.__name__] = space\n"
            "exec(" + repr(source) + ", space.__dict__)\n")
