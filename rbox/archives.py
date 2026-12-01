# Standalone stdlib archive producer for local streams and remote fetch scripts.
# Exports STREAM; tarfile omits xattrs/AppleDouble and rejects changed regular files.

STREAM = '''import os, stat, sys, tarfile
from collections.abc import Callable
from pathlib import Path
class CheckedTarFile(tarfile.TarFile):
    def add(self, name: str | os.PathLike[str], arcname: str | None = None,
            recursive: bool = True, *,
            filter: Callable[[tarfile.TarInfo], tarfile.TarInfo | None] | None = None) -> None:
        before = os.lstat(name)
        super().add(name, arcname, recursive, filter=filter)
        if stat.S_ISREG(before.st_mode):
            after = os.lstat(name)
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                print(f"{arcname or name}: file changed as we read it", file=sys.stderr)
                sys.exit(1)
root = Path(sys.argv[1])
with CheckedTarFile.open(fileobj=sys.stdout.buffer, mode="w|gz") as archive:
    for name in sys.argv[2:]:
        archive.add(root / name, arcname=name)
'''
