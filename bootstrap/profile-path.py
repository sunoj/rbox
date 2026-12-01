# Install the rbox-managed login PATH block without changing other profile bytes.
# Receives toolchain directories as argv[1]; runs as the build user using standard libraries.
import os
import stat
import sys
import tempfile
from pathlib import Path

BEGIN = b"# >>> rbox toolchain PATH >>>"
END = b"# <<< rbox toolchain PATH <<<"


def updated(content: bytes, path: str) -> bytes:
    outside: list[bytes] = []
    managed = False
    for line in content.splitlines(keepends=True):
        marker = line.rstrip(b"\r\n")
        if marker == BEGIN:
            if managed:
                raise ValueError("Nested rbox toolchain PATH block")
            managed = True
        elif marker == END:
            if not managed:
                raise ValueError("Unmatched rbox toolchain PATH block end")
            managed = False
        elif not managed:
            outside.append(line)
    if managed:
        raise ValueError("Unterminated rbox toolchain PATH block")
    preserved = b"".join(outside)
    separator = b"" if not preserved or preserved.endswith(b"\n") else b"\n"
    block = BEGIN + b'\nexport PATH="' + path.encode() + b':$PATH"\n' + END + b"\n"
    return preserved + separator + block


def atomic_write(target: Path, content: bytes, mode: int) -> None:
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.rbox-",
                                         delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def install(home: Path, path: str) -> None:
    profiles = [home / ".profile"]
    profiles.extend(home / name for name in (".bash_profile", ".bash_login")
                    if (home / name).exists())
    changes: list[tuple[Path, bytes, int]] = []
    for profile in profiles:
        target = profile.resolve()
        exists = target.exists()
        original = target.read_bytes() if exists else b""
        mode = stat.S_IMODE(target.stat().st_mode) if exists else 0o644
        replacement = updated(original, path)
        if replacement != original:
            changes.append((target, replacement, mode))
    for target, replacement, mode in changes:
        atomic_write(target, replacement, mode)


if __name__ == "__main__":
    install(Path(os.environ["HOME"]), sys.argv[1])
