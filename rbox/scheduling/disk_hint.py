# Read-only largest-target hints for a disk admission refusal.
# Executed on the remote host; uses confined filesystem walks and shell quoting.
import os
import shlex
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path


def hint(box: str) -> None:
    root = Path.home() / ".rbox"
    parent = root / "target"
    if root.is_symlink() or parent.is_symlink() or not parent.is_dir():
        return
    rows: list[tuple[int, float, str]] = []
    for target in parent.iterdir():
        if target.is_symlink() or not target.is_dir():
            continue
        total, changed = 0, 0.0
        seen: set[tuple[int, int]] = set()
        try:
            device = target.stat().st_dev
            for directory, folders, files in os.walk(target, followlinks=False):
                for path in [Path(directory), *(Path(directory) / n for n in files)]:
                    info = path.lstat()
                    if stat.S_ISDIR(info.st_mode) and info.st_dev != device:
                        raise ValueError("nested filesystem")
                    changed = max(changed, info.st_mtime, info.st_ctime)
                    key = (info.st_dev, info.st_ino)
                    if key not in seen:
                        total += info.st_blocks * 512
                        seen.add(key)
                folders[:] = [n for n in folders if not (Path(directory) / n).is_symlink()]
            rows.append((total, changed, target.name))
        except (OSError, ValueError):
            continue
    for size, changed, name in sorted(rows, reverse=True)[:5]:
        stamp = datetime.fromtimestamp(changed, timezone.utc).isoformat()
        command = shlex.join(["rbox", "clean", box, "--target", name])
        print(f"rbox: ~/.rbox/target/{name}: {size / 1024 ** 3:.1f} GiB; "
              f"last change {stamp}; {command}", file=sys.stderr)


if __name__ == "__main__":
    hint(sys.argv[1])
