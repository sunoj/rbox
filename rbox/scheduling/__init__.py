# Generate queue and disk admission scripts for the existing remote runner seam.
# Exports record_command, acquire, admission and completion; depends on config and the runner.
import shlex
import socket
import sys
import uuid
from pathlib import Path

from rbox import runner
from rbox.config import Box, repo_name
from rbox.scheduling import space, target_cap


def record_command(*arguments: str) -> str:
    return shlex.join(["rbox_record", *arguments])


def record_tool(user: str | None = None, *, repo_slots: int = 1, durable: bool = False) -> str:
    from rbox import admin
    source = Path(__file__).with_name("records.py").read_text().split('\nif __name__ != "__main__":')[0]
    source += "\n" + Path(__file__).with_name("finishing.py").read_text()
    if repo_slots > 1:
        from rbox.slots import finishing
        from rbox.slots.scripts import repository_source
        source += "\n" + repository_source() + "\n" + Path(finishing.__file__).read_text()
        source += "\nfrom functools import partial\nfinish = partial(finish_with_lease, finish)\n"
        if durable:
            source += "remove_checkout = partial(remove_checkout_with_lease, remove_checkout)"
    source += "\nmain(sys.argv[1:])\n"
    command = (f'{admin.runuser()} -u {shlex.quote(user)} -- env HOME="$HOME" python3'
               if user is not None else "python3")
    return "rbox_record() { " + command + " -c " + shlex.quote(source) + ' "$@"; }\n'


def client_host() -> str:
    return socket.gethostname().split(".", 1)[0]


def exclusive(timeout: float, kind: str, *, user: str | None = None,
              reservation: bool = False) -> str:
    from rbox.jobs import lock_script
    from rbox.slots.locks import MAINTENANCE_KINDS
    if kind not in MAINTENANCE_KINDS:
        raise ValueError("Unknown maintenance kind")
    key = kind + "-" + uuid.uuid4().hex
    # reservation also takes the directory lock (fd 8) EX, after the waiter is visible.
    reserve = lock_script(timeout).replace(" 9 ||", " 8 ||") + "\n" if reservation else ""
    return f'''# Maintenance takes box EX before touching runtime, stamps or cross-repo data.
# Its live waiter makes queued jobs drop their leases while running jobs drain.
{record_tool(user)}
{record_command('register', 'waiter', key, '-')} "$$"
trap {shlex.quote(record_command('remove', key))} EXIT
{reserve}{lock_script(timeout)}
rbox_holder={shlex.quote(key)}
{record_command('register', 'holder', key, '-')} "$$" {shlex.quote(client_host())} 2>/dev/null && \
    {record_command('dequeue', key)} || true
rbox_release() {{
    [ -n "$rbox_holder" ] || return 0
    rbox_record remove "$rbox_holder" 2>/dev/null || true
    rbox_holder=''
    exec 9>&-
}}
trap rbox_release EXIT
'''


def acquire(timeout: float, key: str, repo: str, *, on_exit: str | None = None,
            host: str | None = None, before_wait: str = "", repo_slots: int = 1,
            durable: bool = False) -> str:
    from rbox.jobs import lock_script
    from rbox.slots.scripts import acquire as ordered_acquire
    register = record_command("register", "waiter", key, repo)
    holder = record_command("register", "holder", key, repo)
    remove = record_command("remove", key)
    reservation = lock_script(timeout).replace("flock -w", "flock -s -w").replace(" 9 ||", " 8 ||")
    if before_wait:
        reservation = f'''flock -s -w {timeout:g} 8 &
    rbox_waiter=$!
    wait "$rbox_waiter" || {{ echo 'Box lock not acquired within {timeout:g} s' >&2; exit 75; }}
    unset rbox_waiter'''
    return f'''export RBOX_WAIT_JOB={shlex.quote(key)}
exec 8<"$HOME/.rbox"
{record_tool(repo_slots=repo_slots, durable=durable)}
trap {shlex.quote(on_exit or remove)} EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
{before_wait}
{register} "$$" {shlex.quote(client_host() if host is None else host)} 2>/dev/null || true
if ! flock -s -n 8; then
    printf 'rbox: waiting for lock (timeout {timeout:g} s); job {key}; ' >&2
    rbox_record lock-holder >&2 2>/dev/null || true
{reservation}
fi
{ordered_acquire(timeout, repo, interruptible=bool(before_wait), repo_slots=repo_slots, durable=durable)}
unset RBOX_WAIT_JOB
{holder} "$$" {shlex.quote(client_host() if host is None else host)} 2>/dev/null && \
    {record_command('dequeue', key)} || true
'''


def maintenance(box: Box, repo: str) -> str:
    return target_cap.prepare(repo, box.scheduling.target_cap_for(repo) * 1024 ** 2,
                              box.free_floor_gib * 1024 ** 2, numbered=box.repo_slots > 1)


def admission(box: Box, repo: str, directory: str) -> str:
    from rbox.clean.reclamation import script
    cleanup = script(box.name, box.free_floor_gib * 1024 ** 2, protected_repo=repo,
                     already_locked=True, protect=directory, legacy=box.repo_slots == 1)
    hint = Path(__file__).with_name("disk_hint.py").read_text()
    return f'''{target_cap.check(repo, box.scheduling.target_cap_for(repo) * 1024 ** 2)}
{space.SHELL}
( {cleanup}
) >&2
read -r free inodes <<< "$(rbox_disk "$HOME")"
[[ "$free" =~ ^[0-9]+$ ]] || {{ echo 'Invalid disk probe' >&2; exit 1; }}
if (( free < {box.free_floor_gib * 1024 ** 2} )); then
    awk -v free="$free" -v inodes="$inodes" -v box={shlex.quote(box.name)} -v floor={box.free_floor_gib} \
        'BEGIN {{if (inodes != "") note = " (" inodes " inodes free)"
        printf "rbox: %s %.1f GiB free; requires %s GiB%s\\n", box, free / 1048576, floor, note}}' >&2
    python3 -c {shlex.quote(hint)} {shlex.quote(box.name)} || true
    exit 69
fi
'''


def completion(job: str, repo: str, cache_ttl: int = 86400) -> str:
    finish = record_command("finish", job, repo)
    remove = record_command("remove", job)
    return f'''complete_job() {{
    trap '' TERM INT
    code=$1
    trap - EXIT
    rbox_stop_command
    if [ "${{rbox_cancel_signal:-0}}" = 1 ] && [ "$code" = 143 ] && [ -f "$job/cancel" ]; then
        printf 'cancelled\\n' > "$job/state"
    fi
    {finish} "$code" {cache_ttl} || true
    {remove} || true
    rbox_close_leases
    printf '\\nrbox: job {job} exited with code %s\\n' "$code" >> "$job/log"
    printf '%s\\n' "$code" > "$job/exit.tmp"
    mv "$job/exit.tmp" "$job/exit"
    exit "$code"
}}
trap 'complete_job "$?"' EXIT
'''


def directory_repo(directory: str) -> str:
    """work/<repo>/<checkout> keys by <repo>. run has no local source argument, so a flat
    work/<name> keys by the repository containing the cwd (sync and exec key by their local
    source instead); outside any repository it keys by <name>. Both odd cases warn."""
    parts = Path(directory).parts
    if ".rbox" in parts:
        index = parts.index(".rbox")
        if len(parts) > index + 3 and parts[index + 1] == "work":
            return repo_name(parts[index + 2])
        if len(parts) == index + 3 and parts[index + 1] == "work":
            return flat_repo(directory, repo_name(parts[index + 2]))
    return repo_name(str(path_repo()))


def flat_repo(directory: str, name: str) -> str:
    local = git_repo(Path.cwd())
    if local is None:
        print(f"rbox: warning: flat --dir {directory} outside a local repository gets its own"
              f" cold target ~/.rbox/target/{name}; use work/<repo>/<checkout> or --repo",
              file=sys.stderr)
        return name
    repo = repo_name(str(local))
    if repo != name:
        print(f"rbox: warning: flat --dir {directory} keyed by the local repository {repo}"
              f" (target ~/.rbox/target/{repo}); pass --repo if it belongs to another repository",
              file=sys.stderr)
    return repo


def git_repo(directory: Path) -> Path | None:
    """The main repository containing directory, or None outside any repository."""
    try:
        result = runner.run(["git", "rev-parse", "--git-common-dir"], cwd=directory, timeout=10)
    except (OSError, RuntimeError):
        return None
    common = result.stdout.decode(errors="replace").strip()
    if result.code != 0 or not common:
        return None
    return (directory / common).resolve().parent


def path_repo(path: str | Path | None = None) -> Path:
    """The main repository containing path (the cwd by default): a worktree or subdirectory
    keys by the repository, not by its own basename. Outside any repository the path itself
    is the key."""
    directory = Path.cwd() if path is None else Path(path).expanduser().resolve()
    return git_repo(directory) or directory


def repo_key(value: str) -> str:
    """Normalise a 'repository path or name' argument: a directory keys by the repository
    containing it; anything else is already a name."""
    if Path(value).expanduser().is_dir():
        return repo_name(str(path_repo(value)))
    return repo_name(value)
