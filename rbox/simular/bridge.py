# Local runner-compatible Simular bridge; only the vendor child receives BOX_TOKEN.
# Frames noninteractive streams and verifies both trailers before acknowledging remote exit.
import base64
import os
import signal
import subprocess
import sys
import threading
import uuid
from pathlib import Path

# Invoked by absolute path: producer pipelines may change cwd or remove PYTHONPATH.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from rbox.simular.protocol import Stream, send, Upload
from rbox.simular.settings import load_key
from rbox.simular.transport import command


def remote_wrapper() -> str:
    source = Path(__file__).with_name("wrapper.py").read_bytes()
    encoded = base64.b64encode(source).decode()
    return "python3 -c \"import base64;exec(base64.b64decode('" + encoded + "'))\""


def framed(child: subprocess.Popen[bytes], line: str) -> int:
    assert child.stdin is not None and child.stdout is not None and child.stderr is not None
    nonce = uuid.uuid4().hex
    streams = [Stream(nonce, sys.stdout.buffer), Stream(nonce, sys.stderr.buffer, stderr=True)]
    upload = Upload(sys.stdin.buffer, child.stdin, nonce)
    send(child.stdin, [nonce, line])
    threads = [threading.Thread(target=upload.copy, daemon=True)]
    for stream, source in zip(streams, (child.stdout, child.stderr)):
        threads.append(threading.Thread(target=stream.read, args=(source,), daemon=True))
    for thread in threads:
        thread.start()
    for stream in streams:
        stream.done.wait()
    if streams[0].code is None or streams[0].code != streams[1].code:
        raise ValueError("stream truncated")
    upload.finish()
    send(child.stdin, [nonce, "ack"])
    child.stdin.close()
    code = child.wait()
    for thread in threads[1:]:
        thread.join()
    if not all(s.valid for s in streams):
        raise ValueError("stream truncated")
    if code != streams[0].code:
        raise ValueError("stream truncated")
    return code


def stop(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
    for stream in (child.stdin, child.stdout, child.stderr):
        if stream is not None and not stream.closed:
            try:
                stream.close()
            except OSError:
                pass


def main(args: list[str]) -> int:
    node, cli, key_file, machine, user, name, role, *commands = args
    line = command(commands[0] if commands else "", user, name, admin=role == "admin")
    env = dict(os.environ, BOX_TOKEN=load_key(Path(key_file)))
    argv = [node, cli, "rsh", "--box", machine]
    child = subprocess.Popen(
        [*argv, "--", remote_wrapper()] if commands else [*argv, "-t", "--", line],
        env=env, stdin=subprocess.PIPE if commands else None,
        stdout=subprocess.PIPE if commands else None, stderr=subprocess.PIPE if commands else None)
    cancelled = 0
    def interrupted(signum: int, frame: object) -> None:
        nonlocal cancelled
        cancelled = signum
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise SystemExit(128 + signum)
    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        code = framed(child, line) if commands else child.wait()
    except (OSError, ValueError):
        code = 255
        sys.stderr.buffer.write(b"simular: stream truncated\n")
    finally:
        try:
            if not cancelled:
                stop(child)
        finally:
            if cancelled:
                # Unwind wait/close locks before reaping, even if stop was interrupted.
                # Runner allows only 1s; skip buffered cleanup held by stream threads.
                child.kill()
                child.wait()
                os._exit(128 + cancelled)
            signal.signal(signal.SIGTERM, previous)
    return code


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError):
        sys.stderr.write("simular: transport unavailable\n")
        sys.exit(255)
