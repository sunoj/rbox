# Persist node identity and reset invalidation atomically.
# Exports State; depends on configuration paths and resolved peers.
import json
import os
import tempfile
import fcntl
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import re
from collections.abc import Iterator, Sequence

from rbox.config import BoxName, state_dir
from rbox.resolver import Peer


class State:
    def __init__(self, name: BoxName) -> None:
        self.path = state_dir() / f"{name}.json"
        self.known_hosts = state_dir() / f"{name}.known_hosts"
        self.data: dict[str, object] = {}
        # A read-only probe keeps its view in memory; it must never record identity or reset.
        self.persist = True
        self._load()
        self._saved = deepcopy(self.data)

    def _load(self) -> None:
        self.data = {}
        if self.path.exists():
            raw = json.loads(self.path.read_text())
            if not isinstance(raw, dict):
                raise ValueError(f"Invalid state: {self.path}")
            self.data = raw

    def save(self) -> None:
        updates = {key: value for key, value in self.data.items()
                   if key not in self._saved or value != self._saved[key]}
        removed = self._saved.keys() - self.data.keys()
        with self._transaction():
            self.data.update(updates)
            for key in removed:
                self.data.pop(key, None)

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        if not self.persist:
            yield
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._load()
            before = deepcopy(self.data)
            yield
            if self.data != before:
                self._write()
            self._saved = deepcopy(self.data)

    def _write(self) -> None:
        fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".state-")
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(self.data, stream, indent=2)
                stream.write("\n")
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def is_reset(self, peer: Peer, peers: Sequence[Peer] = (), *, policy_denied: bool = False) -> bool:
        identity = self.data.get("identity")
        if identity is not None and identity != list(peer.identity):
            return True
        if self.data.get("reset_pending") is True:
            return True
        if identity == list(peer.identity) and self.data.get("ensure_stamp") and not policy_denied:
            return False
        name = self.path.stem
        replacement = any(p.online and any(re.fullmatch(re.escape(name) + r"-\d+", label)
                          for label in (p.hostname, p.dns.split(".", 1)[0]))
                          for p in [peer, *peers])
        return replacement and (policy_denied or any(
            p.hostname == name and not p.online for p in peers))

    def verify_cached(self, peer: Peer, peers: Sequence[Peer] = ()) -> None:
        """Read-only: a cached peer is usable only if it matches recorded, ensured, unreset state."""
        from rbox.peer_cache import refuse
        if (self.data.get("identity") != list(peer.identity) or not self.data.get("ensure_stamp")
                or self.data.get("reset_pending") is True or self.is_reset(peer, peers)):
            raise refuse(self.path.stem, peer, "identity or reset check")

    def detect(self, peer: Peer, peers: Sequence[Peer] = (), *, policy_denied: bool = False) -> bool:
        if any(p.cache_age is not None for p in [peer, *peers]):
            from rbox.peer_cache import refuse
            raise refuse(self.path.stem, peer, "reset detection")
        with self._transaction():
            changed = self.is_reset(peer, peers, policy_denied=policy_denied)
            if changed:
                self.data["reset_pending"] = True
                self.data.pop("ensure_stamp", None)
                self.data.pop("ensure_time", None)
                if self.persist:
                    self.known_hosts.unlink(missing_ok=True)
        return changed or self.data.get("reset_pending") is True

    def contact(self, peer: Peer) -> None:
        if peer.cache_age is not None:
            return  # Never record an identity or address learned from the peer cache.
        with self._transaction():
            self.data.update(identity=list(peer.identity), last_ip=peer.ip)

    def ensured(self, stamp: str) -> None:
        with self._transaction():
            self.data.update(ensure_stamp=stamp, reset_pending=False,
                             ensure_time=datetime.now(timezone.utc).isoformat())
