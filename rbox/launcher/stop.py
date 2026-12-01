# Lock-free signal stop state shared by the inbox and result services.
# Exports request_stop, stopped and sliced pause; depends only on the stdlib.
import time
from types import FrameType

_stopped = False


def request_stop(number: int, frame: FrameType | None) -> None:
    global _stopped
    _stopped = True


def stopped() -> bool:
    return _stopped


def pause(seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not stopped():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(remaining, 0.2))
    return stopped()
