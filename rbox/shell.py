# Bounded shell launchers for scripts streamed alone or before a binary stdin payload.
# Exports framed, producer and command_scope; temporary scripts and leases stay shell-owned.
import shlex
from pathlib import Path

LOADER = '''import os, subprocess, tempfile
def read_exact(size: int) -> bytes:
    result = bytearray()
    while len(result) < size:
        data = os.read(0, min(65536, size - len(result)))
        if not data:
            raise ValueError("Incomplete shell script")
        result.extend(data)
    return bytes(result)
descriptor, path = tempfile.mkstemp(prefix="rbox-script-")
try:
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(read_exact(int(read_exact(16), 16)))
    code = subprocess.call(["/bin/bash", path])
finally:
    os.unlink(path)
raise SystemExit(code)
'''

PREFIX = '''import os, shutil, sys
shutil.copyfileobj(sys.stdin.buffer, sys.stdout.buffer)
sys.stdout.buffer.flush()
os.execvp(sys.argv[1], sys.argv[1:])
'''


def framed(script: bytes) -> tuple[str, bytes]:
    """Read only the script frame; the invoked Bash keeps the following payload on stdin."""
    return shlex.join(["python3", "-c", LOADER]), f"{len(script):016x}".encode() + script


def producer(command: list[str]) -> list[str]:
    return ["python3", "-c", PREFIX, *command]


def command_scope(measurement: str | None = None, *, extra_repo_fds: bool = False) -> str:
    """Keep leases in the shell and wait for command-group cleanup before completion."""
    source = Path(__file__).with_name("commands.py").read_text()
    source = f"MEASUREMENT = {measurement!r}\n" + source
    close_extra = '''    local repo_fd
    for repo_fd in ${repo_fds[@]+"${repo_fds[@]}"}; do
        if (( repo_fd != 7 )); then eval 'exec '"$repo_fd"'>&-'; fi
    done
''' if extra_repo_fds else ''
    return f'''rbox_command_pid=''
rbox_close_leases() {{
    exec 7>&- 8>&- 9>&-
    if [ -n "${{rbox_lease_slot:-}}" ]; then
        eval 'exec '"$((10 + rbox_lease_slot))"'>&-'
    fi
{close_extra}}}
rbox_stop_command() {{
    [ -n "$rbox_command_pid" ] || return 0
    kill -TERM "$rbox_command_pid" 2>/dev/null || true
    wait "$rbox_command_pid" 2>/dev/null || true
    rbox_command_pid=''
}}
rbox_run() {{
    (
        rbox_close_leases
        exec python3 -c {shlex.quote(source)} "$@"
    ) <&0 &
    rbox_command_pid=$!
    rbox_command_code=0
    wait "$rbox_command_pid" || rbox_command_code=$?
    if [ "${{rbox_interrupted:-0}}" != 0 ]; then exit "$rbox_interrupted"; fi
    rbox_command_pid=''
    return "$rbox_command_code"
}}
'''
