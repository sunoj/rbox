# Durable panel publication, daily visibility renewal and one-shot lease recovery.
# Exports Publisher; all CLI invocations pass through rbox.runner.
import hashlib
import json
import re
import shlex
import tempfile
import time
import uuid
from pathlib import Path

from rbox import runner
from rbox.fleet import number
from rbox.panel import server
from rbox.panel.view import publication

DAY = 86400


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
    data = (json.dumps(task, allow_nan=False) + "\n").encode()
    result = runner.run(["hiboss", "panel", "update", panel_id], data=data)
    error = (result.stderr + result.stdout).decode(errors="replace")
    if result.code and "lease_conflict" in error:
        command = takeover(error, panel_id)
        runner.run(["hiboss", "panel", "state", panel_id]).check()
        result = runner.run(command, data=data)
    result.check()


def takeover(error: str, panel_id: str) -> list[str]:
    for instruction in re.findall(r"`([^`]+)`", error):
        command = shlex.split(instruction)
        if (len(command) == 6 and command[:2] == ["hiboss", "panel"]
                and command[2] in ("update", "stream") and command[3] == panel_id
                and command[4] == "--takeover-epoch" and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", command[5])):
            return command
    raise RuntimeError(error.strip())


class Publisher:
    def __init__(self, path: Path, interval: int = 60, session: str | None = None) -> None:
        self.path = path
        self.interval = interval
        self.session = session
        self.cache = read(path)
        self.swept: str | None = None

    def history(self, shared: str) -> list[float | None]:
        values = self.cache.get("series", []) if self.cache.get("sharedBox") == shared else []
        if not isinstance(values, list) or len(values) > 60:
            raise ValueError("invalid panel history")
        return [None if value is None else number(value) for value in values]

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
            self.cache = {"series": self.cache.get("series"), "sharedBox": self.cache.get("sharedBox")}
        elif "panelId" in self.cache:
            raise ValueError("invalid cached panelId")
        return self.new_panel(document, layout, now)

    def sweep(self, panel_id: str, published: bool = False) -> None:
        if published or self.swept != panel_id:
            server.sweep(panel_id, "rbox-fleet")
            self.swept = panel_id

    def new_panel(self, document: dict[str, object], layout: str, now: float) -> str:
        if "publication" not in self.cache:
            self.cache.update({"publication": document, "runId": uuid.uuid4().hex,
                               "definition": layout})
            save(self.path, self.cache)
        # Publication needs a resolved session; the LaunchAgent has no Claude session, so
        # register one for this project before doctor unless the caller supplied an id.
        if not self.session:
            runner.run(["hiboss", "hook", "session-start"]).check()
        runner.run(["hiboss", "panel", "doctor"]).check()
        with tempfile.TemporaryDirectory() as directory:
            document = Path(directory) / "panel.json"
            document.write_text(json.dumps(self.cache["publication"], allow_nan=False))
            result = runner.run(["hiboss", "panel", "publish", str(document),
                                 "--run-id", str(self.cache["runId"])]).check()
        receipt = json.loads(result.stdout)
        panel_id = receipt.get("panelId") if isinstance(receipt, dict) else None
        if not isinstance(panel_id, str) or not panel_id:
            raise RuntimeError("panel publication receipt has no panelId")
        self.cache.update({"panelId": panel_id, "renewedAt": now,
                           "layout": self.cache["publication"]})
        self.cache.pop("publication", None)
        save(self.path, self.cache)
        self.sweep(panel_id, published=True)
        return panel_id

    def observe(self, task: dict[str, object], names: list[str], shared: str,
                now: float | None = None) -> None:
        now = time.time() if now is None else now
        panel_id = self.publish(task, names, now)
        renewed = number(self.cache.get("renewedAt", 0))
        if now - renewed >= DAY:
            runner.run(["hiboss", "panel", "renew", panel_id, "--ttl", str(DAY)]).check()
            self.cache["renewedAt"] = now
            save(self.path, self.cache)
        update(panel_id, task)
        self.cache.update({"series": task["series"], "sharedBox": shared})
        save(self.path, self.cache)
