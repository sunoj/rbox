# Protocol-agnostic vendor relay fixture: queue raw bytes and discard backlog on child exit.
# A separate Unix control socket gates downstream delivery; stdin is passed through untouched.
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
from typing import BinaryIO

CHUNK = 16384
BACKLOG = 4 * 1024 * 1024


class Relay:
    def __init__(self, control: socket.socket, child: subprocess.Popen[bytes]) -> None:
        self.control, self.child = control, child
        self.gate, self.exited = threading.Event(), threading.Event()
        self.lock = threading.Lock()
        self.counts = [0, 0]
        self.queued = False

    def notice(self, text: str) -> None:
        self.control.sendall(text.encode() + b'\n')

    def capture(self, source: BinaryIO, pending: queue.Queue[bytes | None], index: int) -> None:
        try:
            while data := os.read(source.fileno(), CHUNK):
                pending.put(data)
                with self.lock:
                    self.counts[index] += len(data)
                    if not self.queued and min(self.counts) >= BACKLOG:
                        self.queued = True
                        self.notice('queued')
        finally:
            pending.put(None)
            source.close()

    def deliver(self, pending: queue.Queue[bytes | None], descriptor: int) -> None:
        delivered = 0
        while (data := pending.get()) is not None:
            if delivered >= CHUNK:
                self.gate.wait()
            if self.exited.is_set():
                continue  # Vendor bug: buffered bytes vanish once the remote process exits.
            while data:
                written = os.write(descriptor, data)
                delivered += written
                data = data[written:]

    def control_input(self) -> None:
        try:
            action = self.control.recv(1)
        except OSError:
            return
        if action == b'K':
            os.killpg(self.child.pid, signal.SIGTERM)
        elif action == b'G':
            self.gate.set()

    def run(self) -> int:
        assert self.child.stdout is not None and self.child.stderr is not None
        threads: list[threading.Thread] = []
        for index, source in enumerate((self.child.stdout, self.child.stderr)):
            pending: queue.Queue[bytes | None] = queue.Queue()
            threads.extend([threading.Thread(target=self.capture, args=(source, pending, index)),
                            threading.Thread(target=self.deliver, args=(pending, index + 1))])
        for thread in threads:
            thread.start()
        threading.Thread(target=self.control_input, daemon=True).start()
        code = self.child.wait()
        self.exited.set()
        self.gate.set()
        with self.lock:
            self.notice('exited')
        for thread in threads:
            thread.join()
        # As observed, dropped bytes do not change the vendor's success exit status.
        return max(0, code)


def main() -> int:
    os.environ.pop('BOX_TOKEN', None)  # The real remote never inherits the local vendor token.
    line = sys.argv[sys.argv.index('--') + 1]
    with socket.socket(socket.AF_UNIX) as control:
        control.connect(sys.argv[1])
        with subprocess.Popen(line, shell=True, executable='/bin/bash', stdin=sys.stdin.buffer,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              start_new_session=True) as child:
            try:
                return Relay(control, child).run()
            finally:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()


if __name__ == '__main__':
    sys.exit(main())
