# Generate Linux procfs identity checks for the detached GC loop.
# Shell helpers require exact argv and a granted flock on gc.run; no process signals.


def command_check() -> str:
    return '''gc_loop_command() {
    local gc_arg gc_index=0
    while IFS= read -r -d '' gc_arg; do
        case "$gc_index:$gc_arg" in
            0:/bin/bash|1:--noprofile|2:--norc|3:"$HOME/.rbox/gc-loop.sh"|4:--locked) ;;
            *) return 1 ;;
        esac
        gc_index=$((gc_index + 1))
    done
    [[ "$gc_index" = 4 || "$gc_index" = 5 ]]
}
gc_refresh_proc() { gc_proc_root=/proc; }
gc_open_lock() {
    local gc_fd
    for gc_fd in "$1"/fd/*; do
        [[ "$gc_fd" -ef "$HOME/.rbox/gc.run" ]] && return 0
    done
    return 1
}
gc_owned_lock() {
    local gc_fd gc_line
    for gc_fd in "$1"/fd/*; do
        [[ "$gc_fd" -ef "$HOME/.rbox/gc.run" ]] || continue
        # fdinfo describes this open file description, unlike merely opening gc.run.
        while IFS= read -r gc_line; do
            [[ "$gc_line" = lock:*" FLOCK "*" WRITE "* ]] && return 0
        done < "$1/fdinfo/${gc_fd##*/}"
    done
    return 1
}
'''


def transition_scan() -> str:
    return '''gc_loop_holders() {
    local gc_process
    for gc_process in "$gc_proc_root"/[0-9]*; do
        [[ -O "$gc_process" ]] || continue
        { gc_loop_command < "$gc_process/cmdline"; } 2>/dev/null || continue
        { gc_owned_lock "$gc_process"; } 2>/dev/null && return 0
    done
    return 1
}
gc_holder_pids() {
    local gc_process
    gc_holders=''
    for gc_process in "$gc_proc_root"/[0-9]*; do
        [[ -O "$gc_process" ]] || continue
        if gc_open_lock "$gc_process"; then
            gc_holders="$gc_holders ${gc_process##*/}"
        fi
    done
}
gc_identity() {
    local gc_scans=0 gc_identity_deadline=$((SECONDS + 2))
    gc_holders=''
    while :; do
        gc_refresh_proc
        gc_loop_holders && return 0
        gc_scans=$((gc_scans + 1))
        # Scans cost O(processes); two complete observations survive one exec gap.
        if (( SECONDS >= gc_identity_deadline )); then
            [[ "$gc_scans" -ge 2 ]] && break
        fi
        sleep 0.1
    done
    # Enumerate open descriptors only for the failure diagnostic.
    gc_holder_pids
    return 1
}
'''


def loop_identity() -> str:
    return command_check() + transition_scan()
