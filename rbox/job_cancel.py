# Client protocol for legacy cancellation and terminal-state presentation.
# Uses the existing Remote runner and embeds stdlib scheduling helpers.
import math
import argparse
import shlex
import sys
from pathlib import Path

from rbox import exec_result, scheduling, shell
from rbox.remote import Remote


def parsers(commands: argparse._SubParsersAction) -> None:
    from rbox.jobs import WAIT_TIMEOUT
    wait = commands.add_parser("wait", help="block until a job ends and exit with its code")
    wait.add_argument("box")
    wait.add_argument("job")
    wait.add_argument("--timeout", type=float, default=WAIT_TIMEOUT)
    cancel = commands.add_parser("cancel", help="cancel a job started from this host")
    cancel.add_argument("box")
    cancel.add_argument("job")
    cancel.add_argument("--timeout", type=float, default=30)
    log = commands.add_parser("log", help="show a job's log")
    log.add_argument("box")
    log.add_argument("job")
    log.add_argument("--tail", type=int)


def source() -> str:
    directory = Path(scheduling.__file__).parent
    records = (directory / "records.py").read_text().split('\nif __name__ != "__main__":')[0]
    return records + "\n" + (directory / "cancellation.py").read_text()


def cancel(remote: Remote, job: str, timeout: float = 30) -> int:
    from rbox.jobs import job_path
    job_path(job)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("cancel timeout must be positive and finite")
    program = source() + "\nraise SystemExit(cancel_main(sys.argv[1], sys.argv[2], float(sys.argv[3])))\n"
    command = shlex.join(["python3", "-c", program, job, scheduling.client_host(), str(timeout)])
    result = remote.execute(command, timeout=timeout + 120)
    sys.stdout.write(result.stdout.decode(errors="replace"))
    sys.stderr.write(result.stderr.decode(errors="replace"))
    return result.code


def launch_trap(key: str, *, extra_repo_fds: bool = False) -> str:
    return shell.command_scope(extra_repo_fds=extra_repo_fds) + f'''rbox_cancel_launch() {{
    trap '' TERM INT
    if [ -n "${{rbox_waiter:-}}" ]; then
        kill -TERM "$rbox_waiter" 2>/dev/null || true
        wait "$rbox_waiter" 2>/dev/null || true
    fi
    # Let admission finish: interrupting its in-place cleanup leaves a partial job directory.
    if [ -n "${{rbox_command_pid:-}}" ]; then
        wait "$rbox_command_pid" 2>/dev/null || true
        rbox_command_pid=''
    fi
    rm -f "$HOME/.rbox/slot-$$.tmp"
    job="$HOME/.rbox/jobs/{key}"
    mkdir -p "$job"
    printf 'rbox: job {key} cancelled before start\\n' | tee "$job/log" >&2
    printf '%s\\n' {shlex.quote(scheduling.client_host())} > "$job/client"
    printf 'cancelled\\n' > "$job/state"
    printf '143\\n' > "$job/exit.tmp"
    mv "$job/exit.tmp" "$job/exit"
    exit 79
}}
trap rbox_cancel_launch TERM
'''


def status(path: str) -> str:
    return f'''if [ -f {path}/state ] && [ "$(cat {path}/state)" = cancelled ]; then
    printf 'cancelled:'; cat {path}/client
else cat {path}/exit; fi'''


def outcome(job: str, text: str) -> int:
    if text.startswith("cancelled:"):
        host = text.partition(":")[2]
        print(f"rbox: job {job} cancelled by {host}", file=sys.stderr)
        exec_result.mark("cancelled", "cancelled", job=job, command_exit=143)
        return 79
    if not text.isdigit() or not 0 <= int(text) <= 255:
        raise RuntimeError("Invalid remote job exit code")
    exec_result.mark("completed", "completed", job=job, command_exit=int(text))
    return int(text)


def log_status(path: str, job: str) -> str:
    return f'''if [ "$rbox_log_code" = 0 ] && [ -f {path}/exit ] &&
    [ "$(cat {path}/state 2>/dev/null)" = cancelled ]; then
    {{ printf 'rbox: job {job} cancelled by '; cat {path}/client; }} >&2
fi
exit "$rbox_log_code"
'''
