# Persist the latest acknowledged delivery rate separately from box identity state.
# Exports measured and rate; atomic files avoid overwriting concurrent identity updates.
import math
from pathlib import Path
from rbox.config import state_dir
from rbox.tasks.files import durable_write


def rate(box: str) -> float | None:
    try:
        value = float((state_dir() / 'delivery-rates' / box).read_text())
        return value if math.isfinite(value) and value > 0 else None
    except (OSError, ValueError):
        return None


def measured(box: str, size: int, elapsed: float) -> float | None:
    if elapsed <= 0 or size <= 0:
        return None
    value = size / elapsed
    durable_write(state_dir() / 'delivery-rates' / box, str(value).encode())
    return value


def estimate(remaining: int, value: float | None) -> str:
    return f'{remaining / value:.0f}s' if value else 'unknown'
