# Standalone remote stream encoder; shipped as source, never with credentials.
# Receives command/data/EOF and emits nonce-bound stream digests before waiting for ACK.
import base64
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
from typing import BinaryIO

CHUNK = 32768


def frame(stream: BinaryIO, value: list[object]) -> None:
    stream.write(json.dumps(value, separators=(",", ":")).encode() + b"\n")
    stream.flush()


def output(source: BinaryIO, target: BinaryIO, nonce: str, totals: list[object]) -> None:
    digest = hashlib.sha256()
    count = 0
    while data := os.read(source.fileno(), CHUNK):
        digest.update(data)
        count += len(data)
        frame(target, [nonce, "data", base64.b64encode(data).decode()])
    totals.extend([count, digest.hexdigest()])
    source.close()


def feed(child: subprocess.Popen[bytes], nonce: str, complete: list[bool]) -> None:
    target = child.stdin
    assert target is not None
    opened = True
    try:
        while True:
            raw = sys.stdin.buffer.readline(CHUNK * 2)
            value = json.loads(raw)
            if value == [nonce, "eof"]:
                complete.append(True)
                return
            if len(value) != 3 or value[:2] != [nonce, "data"]:
                return
            data = base64.b64decode(value[2], validate=True)
            if opened:
                try:
                    target.write(data)
                    target.flush()
                except BrokenPipeError:
                    opened = False
    except (ValueError, OSError, TypeError):
        return
    finally:
        if not complete:
            terminate(child)
        try:
            target.close()
        except BrokenPipeError:
            pass


def acknowledged(nonce: str) -> bool:
    # EOF and ACK can arrive in one read: inspect the buffered reader, not fd readiness.
    signal.alarm(60)
    try:
        return json.loads(sys.stdin.buffer.readline(1024)) == [nonce, "ack"]
    finally:
        signal.alarm(0)


def terminate(child: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run() -> int:
    header = json.loads(sys.stdin.buffer.readline(16 * 1024 * 1024))
    nonce, command = header
    if not isinstance(nonce, str) or not isinstance(command, str):
        return 255
    with subprocess.Popen(command, shell=True, executable="/bin/bash", stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as child:
        assert child.stdin is not None and child.stdout is not None and child.stderr is not None
        def interrupted(signum: int, frame: object) -> None:
            terminate(child)
            raise SystemExit(255)
        signal.signal(signal.SIGTERM, interrupted)
        signal.signal(signal.SIGHUP, interrupted)
        complete: list[bool] = []
        totals: list[list[object]] = [[], []]
        threads = [threading.Thread(target=feed, args=(child, nonce, complete), daemon=True)]
        for index, (source, target) in enumerate(((child.stdout, sys.stdout.buffer),
                                                  (child.stderr, sys.stderr.buffer))):
            threads.append(threading.Thread(target=output,
                           args=(source, target, nonce, totals[index]), daemon=True))
        for thread in threads:
            thread.start()
        code = child.wait()
        code = code if code >= 0 else 128 - code
        for thread in threads[1:]:
            thread.join()
        if any(len(total) != 2 for total in totals):
            return 255
        for target, total in zip((sys.stdout.buffer, sys.stderr.buffer), totals):
            frame(target, [nonce, "end", *total, code])
        threads[0].join()
        return code if complete and acknowledged(nonce) else 255


if __name__ == "__main__":
    try:
        sys.exit(run())
    except (ValueError, OSError, TypeError):
        os._exit(255)
