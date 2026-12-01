# Descriptor-anchored deletion and physical protection paths for managed cleanup.
# Exports remove_confined, physical_path and bundle; uses only Python stdlib.
import os
import shutil
import stat
import sys
from pathlib import Path


def physical_path(path: Path) -> Path:
    if not path.is_absolute() or "\n" in str(path) or "\r" in str(path):
        raise ValueError("invalid protected path")
    try:
        path.lstat()
    except FileNotFoundError:
        if path.name == "..":
            raise ValueError("missing ancestor before '..'")
        return physical_path(path.parent) / path.name
    return path.resolve(strict=True)


def parent_descriptor(root: Path, path: Path) -> int:
    parts = path.relative_to(root).parts
    if not root.is_absolute() or not parts or ".." in path.parts:
        raise ValueError("unsafe removal path")
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("symlinked or non-directory confinement root")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root.resolve(strict=True), flags)
    try:
        if (not os.path.samestat(info, os.fstat(descriptor))
                or not os.path.samestat(info, root.lstat())):
            raise ValueError("confinement root changed")
        # Ancestor aliases are resolved once; managed descendants remain no-follow.
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def remove_confined(root: Path, path: Path, *, directory: bool = False,
                    parent_fd: int | None = None) -> None:
    try:
        descriptor = os.dup(parent_fd) if parent_fd is not None else parent_descriptor(root, path)
    except FileNotFoundError:
        if directory:
            raise
        return
    try:
        try:
            info = os.stat(path.name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            if directory:
                raise
            return
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("symlinked removal path")
        if directory:
            if not shutil.rmtree.avoids_symlink_attacks:
                raise ValueError("descriptor-safe tree deletion unavailable")
            shutil.rmtree(path.name, dir_fd=descriptor)
        else:
            os.unlink(path.name, dir_fd=descriptor)
    finally:
        os.close(descriptor)


def bundle() -> str:
    source = Path(__file__).read_text()
    return ("import sys, types\n"
            "for name in ('rbox', 'rbox.scheduling'):\n"
            "    package = types.ModuleType(name)\n"
            "    package.__path__ = []\n"
            "    sys.modules[name] = package\n"
            "deletion = types.ModuleType('rbox.scheduling.deletion')\n"
            "sys.modules[deletion.__name__] = deletion\n"
            "sys.modules['rbox.scheduling'].deletion = deletion\n"
            "exec(" + repr(source) + ", deletion.__dict__)\n")


if __name__ == "__main__":
    try:
        action, *arguments = sys.argv[1:]
        if action == "resolve":
            print(physical_path(Path(arguments[0])))
        else:
            remove_confined(Path(arguments[0]), Path(arguments[1]), directory=action == "tree")
    except (OSError, ValueError, RuntimeError) as error:
        print(f"rbox: cleanup skipped: {error}", file=sys.stderr)
        raise SystemExit(1)
