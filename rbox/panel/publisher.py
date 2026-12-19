# Durable panel publication, per-update visibility renewal and one-shot lease recovery.
# Exports Publisher; all CLI invocations pass through rbox.runner.
import hashlib
import json
import re
import tempfile
import time
import uuid
from pathlib import Path

from rbox import runner
from rbox.fleet import number
from rbox.panel import server
from rbox.panel.view import TRENDS, VISIBILITY, WINDOW, publication



def read(path: Path) -> dict[str, object]:
    if not path.exists():
        return {}
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("invalid panel cache")
    return value


def save(path: Path, value: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, allow_nan=False)
            stream.flush()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def definition(document: dict[str, object]) -> str:
    """Fingerprint of everything but the live state; changes require a definition update."""
    layout = {key: value for key, value in document.items() if key != "initialState"}
    return hashlib.sha256(json.dumps(layout, sort_keys=True).encode()).hexdigest()


def update(panel_id: str, task: dict[str, object]) -> None:
    """One observation that also renews the Watching deadline; a stale lease is taken over once."""
    data = (json.dumps(task, allow_nan=False) + "\n").encode()
    command = ["hiboss", "panel", "update", panel_id, "--renew-for", str(VISIBILITY)]
    result = runner.run(command, data=data)
    error = (result.stderr + result.stdout).decode(errors="replace")
    if result.code and "lease_conflict" in error:
        result = runner.run([*command, "--takeover-epoch", takeover(error)], data=data)
    result.check()


def takeover(error: str) -> str:
    """The live epoch the CLI names after a lease conflict; anything else is not followed."""
    match = re.search(r"--takeover-epoch ([A-Za-z0-9_][A-Za-z0-9_-]*)\b", error)
    if not match:
        raise RuntimeError(error.strip())
    return match.group(1)


def ensure_session(register: bool) -> None:
    """Reuse the CLI's stored session; register one only when doctor finds none.

    Registering on every start created a new session per LaunchAgent restart."""
    result = runner.run(["hiboss", "panel", "doctor"])
    if register and result.code and "hook session-start" in (result.stderr + result.stdout).decode(errors="replace"):
        runner.run(["hiboss", "hook", "session-start"]).check()
        result = runner.run(["hiboss", "panel", "doctor"])
    result.check()


class Publisher:
    def __init__(self, path: Path, interval: int = 60, session: str | None = None) -> None:
        self.path = path
        self.interval = interval
        self.session = session
        self.cache = read(path)
        self.swept: str | None = None

    def trends(self) -> dict[str, list[float | None]]:
        stored = self.cache.get("trends", {})
        if not isinstance(stored, dict):
            raise ValueError("invalid panel trends")
        result: dict[str, list[float | None]] = {}
        for key, values in stored.items():
            if not isinstance(values, list) or len(values) > WINDOW:
                raise ValueError("invalid panel trends")
            result[key] = [None if value is None else number(value) for value in values]
        return result

    def publish(self, task: dict[str, object], names: list[str], now: float) -> str:
        document = publication(task, names, self.interval, self.session)
        layout = definition(document)
        panel_id = self.cache.get("panelId")
        if isinstance(panel_id, str) and panel_id:
            if self.cache.get("definition") == layout:
                self.sweep(panel_id)
                return panel_id
            if server.replace(panel_id, document, layout, self.cache.get("layout"),
                              self.cache.get("definition"), now):
                self.cache.update({"definition": layout, "layout": document})
                save(self.path, self.cache)
                self.sweep(panel_id)
                return panel_id
            result = runner.run(["hiboss", "panel", "complete", panel_id, "--message",
                                 "Replaced by a new card layout"])
            if "panel_ended" not in result.stderr.decode(errors="replace"):
                result.check()
            self.cache = {"trends": self.cache["trends"]} if "trends" in self.cache else {}
        elif "panelId" in self.cache:
            raise ValueError("invalid cached panelId")
        return self.new_panel(document, layout)

    def sweep(self, panel_id: str, published: bool = False) -> None:
        if published or self.swept != panel_id:
            server.sweep(panel_id, "rbox-fleet")
            self.swept = panel_id

    def new_panel(self, document: dict[str, object], layout: str) -> str:
        # A retry reuses the saved document and run id; a changed layout starts a new run.
        if "publication" not in self.cache or self.cache.get("definition") != layout:
            self.cache.update({"publication": document, "runId": uuid.uuid4().hex,
                               "definition": layout})
            save(self.path, self.cache)
        # Publication needs a resolved session; the LaunchAgent has no Claude session.
        ensure_session(register=not self.session)
        with tempfile.TemporaryDirectory() as directory:
            document = Path(directory) / "panel.json"
            document.write_text(json.dumps(self.cache["publication"], allow_nan=False))
            result = runner.run(["hiboss", "panel", "publish", str(document),
                                 "--run-id", str(self.cache["runId"])]).check()
        receipt = json.loads(result.stdout)
        panel_id = receipt.get("panelId") if isinstance(receipt, dict) else None
        if not isinstance(panel_id, str) or not panel_id:
            raise RuntimeError("panel publication receipt has no panelId")
        self.cache.update({"panelId": panel_id, "layout": self.cache["publication"]})
        self.cache.pop("publication", None)
        save(self.path, self.cache)
        self.sweep(panel_id, published=True)
        return panel_id

    def observe(self, task: dict[str, object], names: list[str], now: float | None = None) -> None:
        now = time.time() if now is None else now
        panel_id = self.publish(task, names, now)
        update(panel_id, task)
        self.cache.update({"trends": {key: task[key] for key in TRENDS}})
        for stale in ("series", "sharedBox"):
            self.cache.pop(stale, None)
        save(self.path, self.cache)
