# Cancellation shell fragments for durable attempts; frozen presence is the v1 capability marker.
# Flag-only traps preserve completion, and lock helpers are drained before leases close.

def traps() -> str:
    return "trap 'rbox_cancel_signal=1; rbox_interrupted=143' TERM\ntrap 'rbox_interrupted=130' INT"


def cleanup() -> str:
    return '''if [ -n "${rbox_waiter:-}" ]; then
        kill -TERM "$rbox_waiter" 2>/dev/null || true
        wait "$rbox_waiter" 2>/dev/null || true
    fi
    rm -f "$HOME/.rbox/slot-$$.tmp"'''


def acquire(key: str, repo: str, repo_slots: int = 1) -> str:
    from rbox import jobs, scheduling
    source = scheduling.acquire(jobs.LOCK_TIMEOUT, key, repo, on_exit='complete', host='',
                                before_wait=traps(), repo_slots=repo_slots, durable=True)
    source = source.replace("trap 'exit 143' TERM\ntrap 'exit 130' INT", traps())
    return lock_wait() + source.replace('wait "$rbox_waiter"', 'rbox_wait_lock')


def lock_wait() -> str:
    # A signal between a flag check and Bash wait must not disappear into a long wait.
    return '''rbox_wait_lock() {
    while kill -0 "$rbox_waiter" 2>/dev/null; do
        if [ "$rbox_interrupted" != 0 ]; then exit "$rbox_interrupted"; fi
        sleep 0.1
    done
    wait "$rbox_waiter"
}
'''
