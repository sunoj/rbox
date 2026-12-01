# Remote legacy cancellation across queue, admission and worker phases.
# Embedded with scheduling records; process identities fence every TERM request.
import signal

if __name__ != "__main__":
    from pathlib import Path
    import os
    import sys
    import time
    from rbox.scheduling.records import alive, identity, number, read


def final(root: Path, key: str) -> int | None:
    job = root / "jobs" / key
    if (job / "exit").is_file():
        code = int((job / "exit").read_text())
        if (job / "state").is_file() and (job / "state").read_text().strip() == "cancelled":
            print(f"rbox: job {key} cancelled by {(job / 'client').read_text().strip()}")
            return 79
        print(f"rbox: job {key} exited with code {code}")
        return code
    return None


def terminate(pid: int, expected: str) -> bool:
    try:
        descriptor = os.pidfd_open(pid)
        try:
            if not expected or identity(pid) != expected:
                return False
            signal.pidfd_send_signal(descriptor, signal.SIGTERM)
            return True
        finally:
            os.close(descriptor)
    except ProcessLookupError:
        return False


def request(root: Path, key: str, host: str) -> int | None:
    result = final(root, key)
    if result is not None:
        return result
    job = root / "jobs" / key
    record = read(root / "queue" / key)
    if not alive(record):
        record = next((value for path in [root / "holder", *(root / "holders").glob("*")]
                       if (value := read(path)).get("job") == key and alive(value)), {})
    queued = not job.exists() and bool(record)
    if not queued and not job.is_dir():
        raise ValueError("Unknown job")
    owner = str(record.get("client_host") or "unknown") if queued else (
        (job / "client").read_text().strip() if (job / "client").is_file()
        else str(record.get("client_host") or "unknown") if not (job / "pid").exists() else "unknown")
    if owner != host or owner == "unknown":
        age = max(0, int(time.time() - (number(record.get("started")) if queued
                                      else job.stat().st_mtime)))
        print(f"rbox: refused job {key}; client host {owner}; age {age}s", file=sys.stderr)
        return 77
    if queued:
        terminate(int(str(record["pid"])), str(record["identity"]))
        # The launcher may cross mkdir while TERM is in flight. Re-read on the next poll.
        return None
    if (job / "exit").is_file():
        return final(root, key)
    try:
        with (job / "cancel").open("x") as stream:
            stream.write(f"{host} {time.time()}\n")
    except FileExistsError:
        pass
    if (job / "pid").is_file() and (job / "identity").is_file():
        terminate(int((job / "pid").read_text()), (job / "identity").read_text().strip())
    return None


def cancel_main(key: str, host: str, timeout: float) -> int:
    root = Path.home() / ".rbox"
    deadline = time.monotonic() + timeout
    while True:
        try:
            result = request(root, key, host)
        except (OSError, ValueError, AttributeError) as error:
            print(f"rbox: cannot cancel job {key}: {error}", file=sys.stderr)
            return 1
        if result is not None:
            return result
        if time.monotonic() >= deadline:
            result = final(root, key)
            if result is not None:
                return result
            if not (root / "jobs" / key / "cancel").is_file():
                print(f"rbox: job {key} cancellation not yet recorded; retry cancel", file=sys.stderr)
                return 1
            print(f"rbox: job {key} cancel requested")
            return 75
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
