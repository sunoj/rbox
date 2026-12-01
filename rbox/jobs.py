# Detached, locked jobs with clean environments and bounded status polling.
# Exports start, wait, log and remote_path; depends on ensure and Remote.
import math
import re
import shlex
import sys
import time
import uuid
import codecs

from rbox.ensure import components, require
from rbox.stamps.diagnostic import guard_script
from rbox.remote import Remote
from rbox.runner import CommandTimeout, POLL_TIMEOUT, REMOTE_TIMEOUT, Result
from rbox.config import parse_cache_ttl, repo_name
from rbox import scheduling, shell, toolchain, exec_result, job_cancel

WAIT_TIMEOUT = 3600.0
LOCK_TIMEOUT = 3600.0


class LockTimeout(RuntimeError):
    pass


class JobCancelled(RuntimeError):
    pass


class DiskRefused(RuntimeError):
    pass


def validate_lock_timeout(timeout: float) -> None:
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("lock timeout must be nonnegative and finite")


def lock_script(timeout: float) -> str:
    validate_lock_timeout(timeout)
    return (f"flock -w {timeout:g} 9 || {{ echo 'Box lock not acquired within "
            f"{timeout:g} s' >&2;\n" + scheduling.record_tool() +
            "rbox_record lock-holder >&2 2>/dev/null || echo 'Lock holder: unknown (probe failed)' >&2\n"
            "exit 75; }")


def check_lock(result: Result, timeout: float) -> Result:
    message = f"Box lock not acquired within {timeout:g} s"
    if result.code == 69:
        raise DiskRefused(result.stderr.decode(errors="replace").strip())
    lines = result.stderr.decode(errors="replace").splitlines()
    if result.code and message in lines:
        detail = next((line for line in lines if line.startswith("Lock holder: ")), "")
        raise LockTimeout(message + ("\n" + detail if detail else ""))
    return result.check()


def validate_run(command: list[str], jobs: int, env: list[str], lock_timeout: float) -> None:
    if not command:
        raise ValueError("run/exec requires a command after --")
    if jobs < 1:
        raise ValueError("jobs must be positive")
    for assignment in env:
        if not re.match(r"^[A-Z_][A-Z0-9_]*=", assignment) or "\0" in assignment:
            raise ValueError("env must be KEY=VALUE with an uppercase environment name")
    validate_lock_timeout(lock_timeout)


def remote_path(path: str) -> str:
    if path in ("~", ""):
        return '"$HOME"'
    if path.startswith("~/"):
        return '"$HOME"/' + shlex.quote(path[2:])
    if path.startswith("/"):
        return shlex.quote(path)
    return '"$HOME"/' + shlex.quote(path)


def job_path(job: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{32}", job):
        raise ValueError("Invalid job id")
    return f'"$HOME/.rbox/jobs/{job}"'


def worker(job: str, directory: str, command: list[str], env: list[str] | None = None,
           repo: str | None = None, cache_ttl: int = 86400, *, repo_slots: int = 1) -> str:
    path = job_path(job)
    repo = repo_name(repo) if repo else scheduling.directory_repo(directory)
    load_fds = ('read -r -a repo_fds <<< "${RBOX_REPO_FDS:-}"\nunset RBOX_REPO_FDS\n'
                if repo_slots > 1 else '')
    return f'''set -eu
job={path}
rbox_lease_slot=${{RBOX_SLOT:-}}
{load_fds}{shell.command_scope(extra_repo_fds=repo_slots > 1)}
{scheduling.record_tool(repo_slots=repo_slots)}
{scheduling.completion(job, repo, cache_ttl)}
printf '%s\\n' {shlex.quote(repo)} > "$job/repo"
printf '%s\\n' {shlex.quote(scheduling.client_host())} > "$job/client"
{scheduling.record_command('register', 'holder', job, repo)} "$$" {shlex.quote(scheduling.client_host())}
rbox_cancel_signal=0
rbox_interrupted=0
trap 'rbox_cancel_signal=1; rbox_interrupted=143' TERM
trap 'rbox_interrupted=130' INT
rbox_record identity "$$" > "$job/identity"
printf '%s\\n' "$$" > "$job/pid.tmp"
mv "$job/pid.tmp" "$job/pid"
if [ -f "$job/cancel" ]; then rbox_cancel_signal=1; rbox_interrupted=143; fi
[ "$rbox_interrupted" = 0 ] || exit "$rbox_interrupted"
cd -- {remote_path(directory)}
# Refresh sources under the inherited box lock after any earlier job rebuilt the shared target.
if source_root=$(git rev-parse --show-toplevel 2>/dev/null); then
    (cd -- "$source_root" && git ls-files -z | xargs -0 -r touch -c --)
fi
pwd -P > "$job/directory"
{('export ' + shlex.join(env)) if env else ''}
[ "$rbox_interrupted" = 0 ] || exit "$rbox_interrupted"
rbox_run {shlex.join(command)}
'''


def worker_file(job: str, source: str) -> str:
    delimiter = "RBOX_" + uuid.uuid4().hex
    while delimiter in source.splitlines():
        delimiter = "RBOX_" + uuid.uuid4().hex
    return f"cat > {job_path(job)}/worker.sh <<'{delimiter}'\n{source}\n{delimiter}\n"


def start(remote: Remote, command: list[str], directory: str = "~",
          jobs: int | None = None, *, env: list[str] | None = None,
          lock_timeout: float = LOCK_TIMEOUT, repo: str | None = None,
          cache_ttl: str | None = None) -> str:
    jobs = remote.box.jobs if jobs is None else jobs
    validate_run(command, jobs, env or [], lock_timeout)
    ttl = remote.box.scheduling.cache_ttl if cache_ttl is None else parse_cache_ttl(cache_ttl)
    remote.lock_timeout = lock_timeout
    repo = repo_name(repo) if repo else scheduling.directory_repo(directory)
    from rbox import trust
    trust.admit_run(remote.box, repo, command, env or [])
    expected = require(remote)
    job = uuid.uuid4().hex
    source = worker(job, directory, command, env, repo, ttl, repo_slots=remote.box.repo_slots)
    script = launch_script(remote, job, repo, expected, source, directory, jobs, lock_timeout)
    result = exec_result.launch(remote, script, lock_timeout + REMOTE_TIMEOUT)
    if result.code == 79:
        exec_result.mark("cancelled", "cancelled", job=job)
        raise JobCancelled(f"job {job} cancelled before start")
    result = check_lock(result, lock_timeout)
    if result.stdout.decode().strip() != job:
        raise RuntimeError("Job launch acknowledgement missing; inspect remote jobs before retrying")
    sys.stderr.write(result.stderr.decode(errors="replace"))
    from rbox.job_records import remember_job
    try:
        remember_job(remote, job)
    except Exception as error:
        print(f"rbox: warning: job {job} is running; recovery record unavailable: {error}",
              file=sys.stderr)
    return job


def launch_script(remote: Remote, job: str, repo: str, expected: str, source: str,
                  directory: str, jobs: int, lock_timeout: float) -> str:
    path = job_path(job)
    admission = (scheduling.record_tool() + guard_script(expected, components(remote.box)) +
                 scheduling.admission(remote.box, repo, directory))
    delimiter = "RBOX_" + uuid.uuid4().hex
    while delimiter in admission.splitlines():
        delimiter = "RBOX_" + uuid.uuid4().hex
    multiple = remote.box.repo_slots > 1
    launch_trap = job_cancel.launch_trap(job, extra_repo_fds=multiple)
    repo_env = 'RBOX_REPO_FDS="${repo_fds[*]}" ' if multiple else ''
    return f'''set -eu
umask 077
mkdir -p "$HOME/.rbox"
{scheduling.maintenance(remote.box, repo)}
exec 9>"$HOME/.rbox/lock"
{scheduling.acquire(lock_timeout, job, repo, before_wait=launch_trap,
                    repo_slots=remote.box.repo_slots)}
rbox_run /bin/bash <<'{delimiter}'
set -eu
{admission}
{delimiter}
trap ':' TERM INT
mkdir -p "$HOME/.rbox/jobs"
mkdir {path} {path}/tmp
printf '%s\\n' {shlex.quote(scheduling.client_host())} > {path}/client
{worker_file(job, source)}
{exec_result.launch_boundary()}nohup env -i {toolchain.proxy_env()} HOME="$HOME" \
USER={shlex.quote(remote.box.user)} LOGNAME={shlex.quote(remote.box.user)} \
TMPDIR={path}/tmp RBOX_SLOT="$RBOX_SLOT" {repo_env}\
PATH="{toolchain.job_path()}" \
CARGO_BUILD_JOBS={jobs} CARGO_TERM_COLOR=never \
CARGO_TARGET_DIR={remote_path('~/.rbox/target/' + repo)} \
/bin/bash --noprofile --norc {path}/worker.sh \
> {path}/log 2>&1 < /dev/null &
disown
trap - EXIT
printf '%s\\n' {job}
'''


def wait(remote: Remote, job: str, timeout: float = WAIT_TIMEOUT) -> int:
    from rbox.recovery import observe
    return observe(remote, job, timeout, _wait)


def _wait(remote: Remote, job: str, timeout: float) -> int:
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("wait timeout must be positive and finite")
    path = job_path(job)
    deadline = time.monotonic() + timeout
    command = f'''test -d {path} || {{ echo 'Unknown job' >&2; exit 1; }}
if [ -f {path}/exit ]; then {job_cancel.status(path)}; fi'''
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return timed_out(job, timeout)
        try:
            result = remote.execute(command, timeout=min(POLL_TIMEOUT, remaining)).check()
        except CommandTimeout:
            # A poll is idempotent: a slow round trip is not a job failure; poll again.
            continue
        text = result.stdout.decode().strip()
        if text:
            return job_cancel.outcome(job, text)
        time.sleep(min(1, max(0, deadline - time.monotonic())))


def log(remote: Remote, job: str, tail: int | None = None) -> int:
    from rbox.job_records import load
    plan = load(job, remote)
    if plan is not None:
        remote.expected_identity = plan.identity
    path = job_path(job)
    if tail is not None and tail < 0:
        raise ValueError("tail must be nonnegative")
    command = f"cat {path}/log" if tail is None else f"tail -n {tail} {path}/log"
    command = f'rbox_log_code=0\n{command} || rbox_log_code=$?\n' + job_cancel.log_status(path, job)
    result = remote.execute(command).check()
    sys.stdout.write(result.stdout.decode(errors="replace"))
    sys.stderr.write(result.stderr.decode(errors="replace"))
    return 0


def timed_out(job: str, timeout: float) -> int:
    exec_result.mark("timed_out", "follow_timeout", job=job)
    print(f"rbox: job {job} still running after {timeout:g} s; the job continues on the box",
          file=sys.stderr)
    return 124


def follow(remote: Remote, job: str, timeout: float = WAIT_TIMEOUT) -> int:
    from rbox.recovery import observe
    return observe(remote, job, timeout, _follow)


def _follow(remote: Remote, job: str, timeout: float) -> int:
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("wait timeout must be positive and finite")
    path = job_path(job)
    deadline = time.monotonic() + timeout
    offset = 0
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return timed_out(job, timeout)
        command = f'''test -d {path} || {{ echo 'Unknown job' >&2; exit 1; }}
if [ -f {path}/exit ]; then {job_cancel.status(path)}; else printf '\\n'; fi
tail -c +{offset + 1} {path}/log'''
        try:
            result = remote.execute(command, timeout=min(POLL_TIMEOUT, remaining)).check()
        except CommandTimeout:
            # Same offset next time, so a timed-out poll loses no output.
            continue
        except (OSError, ValueError, RuntimeError):
            exec_result.mark("unknown", "transport_lost", job=job)
            raise
        code, separator, chunk = result.stdout.partition(b"\n")
        if not separator:
            raise RuntimeError("Invalid remote job exit code")
        sys.stdout.write(decoder.decode(chunk, final=bool(code)))
        sys.stdout.flush()
        offset += len(chunk)
        if code:
            return job_cancel.outcome(job, code.decode())
        time.sleep(min(2, max(0, deadline - time.monotonic())))
