# Generate a detached build-user reclamation loop with a lifetime singleton lock.
# Exports install/probe; includes shipped reclamation content in ensure's environment stamp.
import hashlib
import shlex

from rbox.clean.reclamation import script
from rbox.clean.gc_identity import loop_identity
from rbox import admin, shell
from rbox.config import Box

SYSTEMD_UNITS = "/etc/systemd/system"
LIBRARY = "/usr/local/lib"
WORKER_HEADER = '''#!/bin/bash
# Reclamation runs with a fixed environment and the build user's home as cwd.
# Generated from the same routine as admission; lock contention is a successful skip.'''


def name(box: Box) -> str:
    return "rbox-gc-" + box.user


def lock_guard() -> str:
    return '''[[ ! -L "$HOME/.rbox/gc.run" ]] || {
    echo 'Refusing symlink rbox gc.run lock' >&2
    exit 1
}
'''


def reload_check() -> str:
    prefix = shlex.quote(WORKER_HEADER + "\n")
    return f'''    gc_version=$(exec 6>&-; sed -n '/^GC_VERSION=/{{p;q;}}' "$0" 2>/dev/null || true)
    if [[ -n "$gc_version" && "$gc_version" != "GC_VERSION=$GC_VERSION" ]]; then
        gc_prefix=$(exec 6>&-; sed -n '1,4p' "$0" 2>/dev/null || true)
        if [[ "$gc_prefix" = {prefix}"$gc_version" ]] &&
           [[ "$gc_version" =~ ^GC_VERSION=[0-9a-f]{{64}}$ ]] &&
           /bin/bash --noprofile --norc -n "$0" 6>&- 2>/dev/null; then
            exec /bin/bash --noprofile --norc "$0" --locked
        fi
        printf '%s\\n' 'Cannot reload rbox gc-loop.sh: invalid syntax or GC_VERSION assignment' \\
            >>"$HOME/.rbox/gc.log"
    fi
'''


def worker(box: Box, *, stamp_bytes: bool = False) -> str:
    # stamp_bytes retains the original encoding solely for environment identity.
    routine = script(box.name, box.free_floor_gib * 1024 ** 2, skip_busy=True, lock_timeout=0,
                     legacy=box.repo_slots == 1)
    command, frame = shell.framed(routine.encode())
    invocation = (f"/bin/bash --noprofile --norc -c {shlex.quote(routine)} 6>&- || true"
                  if stamp_bytes else
                  f"{command} <<'RBOX_GC_ROUTINE' 6>&- || true\n"
                  + frame.decode() + "\nRBOX_GC_ROUTINE")
    body = f'''{WORKER_HEADER}
set -eu
export PATH={admin.system_path()}
umask 077
cd -- "$HOME"
{lock_guard()}\
if [[ "${{1-}}" != --locked ]]; then
    exec 6>>"$HOME/.rbox/gc.run" || {{
        echo 'Cannot open rbox gc.run lock' >&2
        exit 1
    }}
fi
gc_status=0
flock -w 10 -E 75 6 || gc_status=$?
case "$gc_status" in
    0) ;;
    75) exit 0 ;;
    *)
        echo "Cannot lock rbox gc.run: flock exit $gc_status" >&2
        exit 1 ;;
esac
while :; do
{reload_check()}\
    {invocation}
    sleep "$((3600 + RANDOM % 901))" 6>&-
done
'''
    version = hashlib.sha256(body.encode()).hexdigest()
    return body.replace('set -eu\n', f'GC_VERSION={version}\nset -eu\n', 1)


def lock_probe() -> str:
    return loop_identity() + '''gc_alive() {
    gc_status=0
    (
''' + lock_guard() + '''\
        exec 6>>"$HOME/.rbox/gc.run" || {
            echo 'Cannot open rbox gc.run lock' >&2
            exit 2
        }
        flock -n -E 75 6
    ) || gc_status=$?
    case "$gc_status" in
        0) return 1 ;;
        75)
            gc_identity && return 0
            echo "rbox gc.run is held by a non-loop process (pids:${gc_holders:- unknown})" >&2
            exit 1 ;;
        *)
            echo "Cannot probe rbox gc.run: lock exit $gc_status" >&2
            exit 1 ;;
    esac
}
'''


def legacy_cleanup(box: Box) -> str:
    unit = name(box)
    service = shlex.quote(f"{SYSTEMD_UNITS}/{unit}.service")
    timer = shlex.quote(f"{SYSTEMD_UNITS}/{unit}.timer")
    return f'''if [ -e {service} ] || [ -e {timer} ]; then
    if command -v systemctl >/dev/null; then
        systemctl disable --now {unit}.timer {unit}.service >/dev/null 2>&1 || true
    fi
    rm -f -- {service} {timer}
    if command -v systemctl >/dev/null; then
        systemctl daemon-reload >/dev/null 2>&1 || true
    fi
fi
rm -f -- {shlex.quote(f"{LIBRARY}/{unit}.sh")}
'''


def lifecycle(box: Box, *, stamp_bytes: bool = False) -> str:
    content = worker(box, stamp_bytes=stamp_bytes)
    write_worker = (f"printf '%s' {shlex.quote(content)} > \"$gc_tmp\"" if stamp_bytes else
                    "cat > \"$gc_tmp\" <<'RBOX_GC_WORKER'\n" + content + "RBOX_GC_WORKER")
    # Parse the complete stdin script before a Bash 3.2 lock-probe subshell can rewind input.
    return f'''(
set -eu
[[ "$HOME" == /* ]] || {{ echo 'Build user home unavailable' >&2; exit 1; }}
umask 077
cd -- "$HOME"
mkdir -p -- "$HOME/.rbox"
exec 7>>"$HOME/.rbox/gc.lock"
flock -x 7
gc_tmp=$(mktemp "$HOME/.rbox/gc-loop.XXXXXX")
trap 'rm -f -- "$gc_tmp"' EXIT
{write_worker}
if ! cmp -s -- "$gc_tmp" "$HOME/.rbox/gc-loop.sh"; then
    mv -f -- "$gc_tmp" "$HOME/.rbox/gc-loop.sh"
fi
{lock_probe()}
gc_alive && exit 0
# Close all inherited descriptors before detaching, including saved shell transport streams.
python3 -c 'import os, sys
os.closerange(3, os.sysconf("SC_OPEN_MAX"))
os.execvp(sys.argv[1], sys.argv[1:])
' setsid nohup /bin/bash --noprofile --norc "$HOME/.rbox/gc-loop.sh" \
    </dev/null >>"$HOME/.rbox/gc.log" 2>&1 &
gc_deadline=$((SECONDS + 15))
while (( SECONDS < gc_deadline )); do
    gc_alive && exit 0
    sleep 0.1
done
echo 'rbox disk reclamation loop failed to start' >&2
exit 1
)
'''


def probe(box: Box, *, stamp_bytes: bool = False) -> str:
    return (as_user(box, stamp_bytes=stamp_bytes) +
            'gc_status=$?\nif [ "$gc_status" != 0 ]; then exit "$gc_status"; fi\n')


def as_user(box: Box, *, stamp_bytes: bool = False) -> str:
    user = shlex.quote(box.user)
    path = admin.system_path()
    return f'''{admin.runuser(absolute=True)} -u {user} -- /usr/bin/env -i HOME="$HOME" \
    USER={user} LOGNAME={user} PATH={path} /bin/bash --noprofile --norc -s <<'RBOX_GC_LIFECYCLE'
{lifecycle(box, stamp_bytes=stamp_bytes)}RBOX_GC_LIFECYCLE
'''


def install(box: Box, *, stamp_bytes: bool = False) -> bytes:
    return (legacy_cleanup(box) + probe(box, stamp_bytes=stamp_bytes)).encode()
