# Confined target accounting and idle-only cache reclamation on the build host.
# Executed as a standalone Python script; uses Python stdlib, remote df and inherited home.
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

from rbox.scheduling.deletion import remove_confined
from rbox.scheduling.space import capped
from rbox.scheduling.target_walk import SkippedTarget, entries

REPORT_BUDGET_SECONDS = 2.0


def confined(root: Path, path: Path) -> None:
    current = root
    for part in ("", *path.relative_to(root).parts):
        current /= part
        if current.is_symlink():
            raise SkippedTarget("symlinked target maintenance path")



def size_kib(path: Path, *, tolerate_missing: bool = False, deadline: float | None = None) -> int:
    total = 0
    seen: set[tuple[int, int]] = set()
    for child in entries(path, tolerate_missing=tolerate_missing, deadline=deadline):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("target reporting budget exhausted")
        try:
            info = child.lstat()
        except FileNotFoundError:
            if tolerate_missing:
                continue
            raise
        key = (info.st_dev, info.st_ino)
        if key not in seen:
            total += info.st_blocks * 512
            seen.add(key)
    return (total + 1023) // 1024


def disk_free_kib(home: Path) -> int:
    result = subprocess.run(["df", "-Pk", str(home)], check=True, capture_output=True,
                            text=True, timeout=10, env={**os.environ, "LC_ALL": "C"})
    lines = result.stdout.splitlines()
    fields = lines[1].split() if len(lines) > 1 else []
    if len(fields) < 4 or not fields[3].isdigit():
        raise ValueError("invalid disk probe")
    return capped(int(fields[3]) * 1024, home) // 1024


def largest_reclaimable(root: Path, target: Path, size: int) -> bool:
    for other in target.parent.iterdir():
        if other == target or other.is_symlink() or not other.is_dir():
            continue
        try:
            confined(root, root / "warm" / other.name)
            other_size = size_kib(other)
        except ValueError:
            continue  # Symlinked metadata or nested mounts make this cache ineligible.
        if other_size > size:
            return False
    return True  # Ties may reclaim the requested repository only.


def stale_executables(root: Path, target: Path) -> list[Path]:
    confined(root, target)
    groups: dict[tuple[Path, str], list[Path]] = {}
    for path in entries(target):
        parts = path.relative_to(target).parts
        if len(parts) not in (3, 4) or path.parent.name != "deps":
            continue
        match = re.fullmatch(r"(.+)-[0-9a-fA-F]{16}(?:\.exe)?", path.name)
        info = path.lstat()
        if not match or not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111:
            continue
        confined(root, path)
        groups.setdefault((path.parent, match[1]), []).append(path)
    stale: set[Path] = set()
    for paths in groups.values():
        newest = max(path.stat().st_mtime_ns for path in paths)
        for path in paths:
            if path.stat().st_mtime_ns >= newest:
                continue
            stale.add(path)
    for path in list(stale):
        stem = path.with_suffix("") if path.suffix == ".exe" else path
        siblings = (stem, Path(str(stem) + ".exe"))
        if any(sibling.exists() and sibling not in stale for sibling in siblings):
            continue
        depfile = Path(str(stem) + ".d")
        if depfile.is_file() and not depfile.is_symlink():
            confined(root, depfile)
            stale.add(depfile)
    return sorted(stale)


def prunable_kib(paths: list[Path]) -> int:
    inodes: dict[tuple[int, int], tuple[os.stat_result, int]] = {}
    for path in paths:
        info = path.lstat()
        key = (info.st_dev, info.st_ino)
        count = inodes.get(key, (info, 0))[1]
        inodes[key] = (info, count + 1)
    freed = sum(info.st_blocks * 512 for info, count in inodes.values() if count == info.st_nlink)
    return (freed + 1023) // 1024


def prune(root: Path, target: Path, dry_run: bool = False) -> tuple[int, bool]:
    paths = stale_executables(root, target)
    stamp = root / "warm" / target.name
    confined(root, stamp)
    freed = prunable_kib(paths)
    if not dry_run:
        for path in paths:
            confined(root, path)
            remove_confined(root, path)
        if paths:
            confined(root, stamp)
            remove_confined(root, stamp)
    return freed, bool(paths)


def clean_prune(root: Path, target: Path, dry_run: bool) -> None:
    try:
        freed, _ = prune(root, target, dry_run)
    except SkippedTarget as error:
        print(f"rbox: {target.name} stale executables skipped: {error}", file=sys.stderr)
        freed = 0
    verb = "would free" if dry_run else "freed"
    print(f"rbox: {target.name} stale executables {verb} {freed / 1048576:.1f} GiB", file=sys.stderr)
    print(freed)


def reclaim(root: Path, target: Path, cap: int, min_free: int = 0) -> None:
    before = size_kib(target)
    if not target.is_dir():
        return
    pressure = (before <= cap and min_free > 0 and disk_free_kib(root.parent) < min_free
                and largest_reclaimable(root, target, before))
    if before <= cap and not pressure:
        return
    stamp = root / "warm" / target.name
    confined(root, stamp)
    # Incremental state is cheapest to rebuild; retain other artifacts if it suffices.
    changed = False
    for path in list(entries(target)):
        if (len(path.relative_to(target).parts) in (2, 3) and path.name == "incremental"
                and path.is_dir() and not path.is_symlink()):
            confined(root, path)
            if path.exists():
                confined(root, path)
                remove_confined(root, path, directory=True)
                changed = True
    after = size_kib(target)
    stage = "incremental"
    if after > cap or pressure:
        _, pruned = prune(root, target)
        if pruned:
            changed = True
            stage += ", stale executables"
        after = size_kib(target)
    if after > cap:
        confined(root, target)
        remove_confined(root, target, directory=True)
        stage += ", target cache"
        after = 0
    elif not changed:
        return
    confined(root, stamp)
    remove_confined(root, stamp)
    print(f"rbox: {target.name} reclaimed {stage}; target {before / 1048576:.1f}"
          f" -> {after / 1048576:.1f} GiB", file=sys.stderr)


def prepare(root: Path, target: Path, cap: int, min_free: int = 0) -> None:
    # EX excludes every shared lifecycle reservation, including jobs waiting on fd 9.
    # Nonblocking acquisition avoids a lock-order cycle with existing box operations.
    confined(root, root / "lock")
    descriptor = os.open(root, os.O_RDONLY)
    try:
        with (root / "lock").open("a") as lock:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            reclaim(root, target, cap, min_free)
    finally:
        os.close(descriptor)


def report(root: Path) -> dict[str, float | None]:
    parent = root / "target"
    try:
        confined(root, parent)
        paths = sorted(parent.iterdir())
    except (OSError, ValueError):
        return {}
    deadline = time.monotonic() + REPORT_BUDGET_SECONDS
    sizes: dict[str, float | None] = {}
    for path in paths:
        try:
            if not path.is_symlink() and not path.is_dir():
                continue
            confined(root, path)
            sizes[path.name] = size_kib(path, tolerate_missing=True, deadline=deadline) / 1048576
        except (OSError, ValueError):
            sizes[path.name] = None
    return sizes


def maintain_or_check(root: Path, target: Path, action: str, cap: int, min_free: int) -> None:
    try:
        confined(root, target)
        if action == "prepare":
            prepare(root, target, cap, min_free)
        elif action == "check":
            size = size_kib(target)
            if size > cap:
                print(f"rbox: warning: {target.name} target {size / 1048576:.1f} GiB exceeds "
                      f"target_cap_gib {cap / 1048576:g}; cleanup deferred; continuing job", file=sys.stderr)
    except SkippedTarget as error:
        print(f"rbox: {target.name} target maintenance and cap check skipped: {error}", file=sys.stderr)


def main(arguments: list[str]) -> int:
    action, repo, raw_cap, raw_min_free = arguments
    root = Path.home().resolve() / ".rbox"
    if action == "report":
        print(json.dumps(report(root)))
        return 0
    confined(root, root)
    if not repo or Path(repo).name != repo or repo in (".", ".."):
        raise ValueError("invalid target repository")
    target = root / "target" / repo
    if action == "prune":
        clean_prune(root, target, bool(int(raw_cap)))
        return 0
    cap = int(raw_cap)
    if cap <= 0:
        raise ValueError("target cap must be positive")
    min_free = int(raw_min_free)
    if min_free < 0:
        raise ValueError("minimum free disk must be nonnegative")
    maintain_or_check(root, target, action, cap, min_free)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"rbox: target maintenance failed: {error}", file=sys.stderr)
        raise SystemExit(1)
