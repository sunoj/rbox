# Optional, best-effort HTTPS wake requests with private per-box debounce state.
# Exports Wake, parse, recent, record and wake; a box with devin = {...} uses rbox.devin.wake.
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from rbox.tailscale.credentials import secret_file

if TYPE_CHECKING:
    from rbox.config import Box


@dataclass(frozen=True)
class Wake:
    url: str
    token: str = field(repr=False)
    min_interval: int = 600


def parse(raw: object) -> Wake:
    if not isinstance(raw, dict) or set(raw) - {"url", "token_file", "min_interval"}:
        raise ValueError("wake must be a table containing url, token_file and optional min_interval")
    url = raw.get("url")
    if not isinstance(url, str) or any(char.isspace() or ord(char) < 32 for char in url):
        raise ValueError("wake.url must be an HTTPS URL without userinfo")
    try:
        parts = urllib.parse.urlsplit(url)
        valid = (parts.scheme == "https" and bool(parts.hostname)
                 and parts.username is None and parts.password is None)
        parts.port
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("wake.url must be an HTTPS URL without userinfo")
    path = raw.get("token_file")
    if not isinstance(path, str) or not path.strip():
        raise ValueError("wake.token_file must be a nonempty string")
    interval = raw.get("min_interval", 600)
    if type(interval) is not int or interval < 0:
        raise ValueError("wake.min_interval must be a nonnegative integer")
    return Wake(url, secret_file(Path(path).expanduser(), "wake"), interval)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: urllib.request.Request, fp: object, code: int,
                         msg: str, headers: object, newurl: str) -> None:
        return None


def post(request: urllib.request.Request) -> int:
    # Redirects are non-2xx failures; never forward a bearer token to another URL.
    with urllib.request.build_opener(_NoRedirect()).open(request, timeout=10) as response:
        return int(response.status)


def recent(path: Path, now: float, interval: int) -> bool:
    try:
        previous = float(path.read_text())
        return math.isfinite(previous) and 0 <= now - previous < interval
    except (OSError, ValueError):
        return False


def record(path: Path, timestamp: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".wake-")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(str(timestamp) + "\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def wake(box: Box, action: str) -> None:
    if box.devin is not None:
        from rbox.devin.wake import wake as devin_wake
        devin_wake(box, action)
        return
    if box.wake is None:
        return
    from rbox.config import state_dir
    reason = "request failed"
    try:
        path = state_dir() / "wake" / box.name
        if recent(path, time.time(), box.wake.min_interval):
            return
        request = urllib.request.Request(
            box.wake.url, method="POST",
            headers={"Authorization": f"Bearer {box.wake.token}",
                     "Content-Type": "application/json"},
            data=json.dumps({"source": "rbox", "box": box.name, "action": action}).encode())
        code = post(request)
        if 200 <= code < 300:
            record(path, time.time())
            print(f"rbox: woke {box.name}", file=sys.stderr)
            return
        reason = f"HTTP {code}"
    except urllib.error.HTTPError as error:
        reason = f"HTTP {error.code}"
        error.close()
    except TimeoutError:
        reason = "timeout"
    except urllib.error.URLError:
        reason = "network error"
    except Exception:
        # Exception text can contain credentials or server data: never emit it.
        pass
    print(f"rbox: wake {box.name} failed: {reason}; continuing", file=sys.stderr)
