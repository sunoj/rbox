# Separate legacy sync byte-progress overlay; never changes stamped holder records.
# Exports Progress and overlay; standalone stdlib source is embedded by receiver/probe.
import json
import math
import os
import re
import time
from pathlib import Path


class Progress:
    def __init__(self, root: Path, key: str) -> None:
        self.path = root / 'sync-progress' / key
        self.received = 0
        self.saved = 0.0

    def update(self, size: int) -> None:
        self.received += size
        now = time.monotonic()
        if size and now - self.saved < 1:
            return
        self.path.parent.mkdir(exist_ok=True)
        if self.path.parent.is_symlink():
            raise ValueError('Unsafe sync progress directory')
        temporary = self.path.with_suffix('.tmp')
        try:
            with open(temporary, 'x', opener=lambda path, flags: os.open(
                    path, flags | os.O_NOFOLLOW, 0o600)) as stream:
                json.dump({'received_bytes': self.received, 'last_progress_at': time.time()}, stream)
            temporary.replace(self.path)
            self.saved = now
        finally:
            temporary.unlink(missing_ok=True)


def progress_fields(root: Path, key: object) -> dict[str, object]:
    if not isinstance(key, str) or not re.fullmatch(r'sync-[a-f0-9]{32}', key):
        return {}
    try:
        value = json.loads((root / 'sync-progress' / key).read_text())
        count, last = value['received_bytes'], value['last_progress_at']
        if type(count) is not int or count < 0 or type(last) not in (int, float):
            return {}
        if not math.isfinite(last) or last < 0:
            return {}
        return {'received_bytes': count, 'last_progress_at': last,
                'idle_s': int(max(0, time.time() - last))}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def overlay(root: Path, snapshot: dict[str, object]) -> dict[str, object]:
    snapshot.update(progress_fields(root, snapshot.get('holder')))
    holders = snapshot.get('holders', [])
    if isinstance(holders, list):
        for holder in holders:
            if isinstance(holder, dict):
                holder.update(progress_fields(root, holder.get('job')))
    return snapshot
