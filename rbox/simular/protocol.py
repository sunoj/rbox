# Local framed-stream decoder and input producer for the Simular bridge.
# Exports Stream, send, upload; validates binary data, byte totals, digest and exit status.
import base64
import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass, field
from typing import BinaryIO

CHUNK = 32768


def send(target: BinaryIO, value: list[object]) -> None:
    target.write(json.dumps(value, separators=(",", ":")).encode() + b"\n")
    target.flush()


class Upload:
    def __init__(self, source: BinaryIO, target: BinaryIO, nonce: str) -> None:
        self.source, self.target, self.nonce = source, target, nonce
        self.lock = threading.Lock()
        self.closed = False

    def finish(self) -> None:
        with self.lock:
            if not self.closed:
                send(self.target, [self.nonce, "eof"])
                self.closed = True

    def copy(self) -> None:
        try:
            while data := os.read(self.source.fileno(), CHUNK):
                with self.lock:
                    if self.closed:
                        return
                    send(self.target, [self.nonce, "data", base64.b64encode(data).decode()])
            self.finish()
        except (OSError, ValueError):
            pass


@dataclass
class Stream:
    nonce: str
    target: BinaryIO
    stderr: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    code: int | None = None
    valid: bool = False

    def read(self, source: BinaryIO) -> None:
        digest = hashlib.sha256()
        count = 0
        try:
            while raw := source.readline(CHUNK * 2):
                if not raw.endswith(b"\n"):
                    raise ValueError
                # Vendor wake notices are out-of-band, never remote stderr or an error.
                if self.stderr and self.code is None and re.fullmatch(
                    rb"box: (?:waking [^\r\n]+|[^\r\n]+ is starting)\n", raw
                ):
                    continue
                value = json.loads(raw)
                if not isinstance(value, list) or value[:1] != [self.nonce] or self.code is not None:
                    raise ValueError
                if len(value) == 3 and value[1] == "data":
                    data = base64.b64decode(value[2], validate=True)
                    self.target.write(data)
                    self.target.flush()
                    digest.update(data)
                    count += len(data)
                elif (len(value) == 5 and value[1] == "end" and value[2] == count
                      and value[3] == digest.hexdigest() and type(value[4]) is int
                      and 0 <= value[4] <= 255):
                    self.code = value[4]
                    self.done.set()
                else:
                    raise ValueError
            self.valid = self.code is not None
        except (ValueError, OSError, TypeError):
            self.valid = False
        finally:
            self.done.set()
            source.close()
