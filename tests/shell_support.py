# Test-only timeout adapter for local executions of generated remote shell scripts.
# Exports install_timeout and run_script; fixture scripts execute from files, never argv buffers.
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rbox import runner


def run_script(script: str, *, options: tuple[str, ...] = (), data: bytes | None = None,
               env: dict[str, str] | None = None, timeout: float = 60,
               cwd: Path | None = None) -> runner.Result:
    from rbox import runner
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "script.sh"
        path.write_text(script)
        path.chmod(0o600)
        return runner.run(["/bin/bash", *options, str(path)], data=data, env=env,
                          timeout=timeout, cwd=cwd)


def install_timeout(directory: Path, path: str) -> None:
    """Add a stand-in only when the remote fixture's PATH has no timeout command."""
    if shutil.which("timeout", path=path):
        return
    executable = directory / "timeout"
    executable.write_text(f"#!{sys.executable}\n" + Path(__file__).read_text())
    executable.chmod(0o755)


def timeout_command(arguments: list[str]) -> int:
    seconds = float(arguments[0].removesuffix("s"))
    child = subprocess.Popen(arguments[1:], start_new_session=True)
    try:
        code = child.wait(timeout=seconds)
        return code if code >= 0 else 128 - code
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()
        return 124


if __name__ == "__main__":
    raise SystemExit(timeout_command(sys.argv[1:]))
