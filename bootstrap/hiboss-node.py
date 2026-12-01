# Sample a Linux build box and maintain one durable HiBoss panel per boot.
# Exports Sampler, Node and publication; standalone Python 3.11+ stdlib only.
import fcntl
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from hiboss_definition import fingerprint, replace
from hiboss_work import collect

INTERVAL, RENEW_INTERVAL, TTL = 60, 6 * 3600, 604800
Runner = Callable[[list[str], str | None], subprocess.CompletedProcess[str]]


def read(path: Path) -> dict[str, object]:
    value = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(value, dict):
        raise ValueError("invalid node record")
    return value


def save(path: Path, value: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def live_record(path: Path, proc: Path) -> dict[str, object]:
    try:
        record = read(path)
        pid = record.get("pid")
        if type(pid) is int and pid > 0:
            identity = (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19]
            if identity == record.get("identity"):
                return record
    except (OSError, ValueError, IndexError):
        pass
    return {}


def rbox_state(home: Path, proc: Path, now: float) -> dict[str, object]:
    root = home / ".rbox"
    holder = live_record(root / "holder", proc)
    lock = "free"
    if holder:
        started = holder.get("started")
        age = max(0, int(now - started)) if isinstance(started, (int, float)) else 0
        lock = f"{holder.get('repo', '?')} · {age}s"
    elif (root / "lock").exists():
        with (root / "lock").open("r") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock = "busy (holder unavailable)"
    return {"lock": lock,
            "waiting": sum(bool(live_record(path, proc)) for path in (root / "queue").glob("*")),
            "running": sum(job.is_dir() and not (job / "exit").exists()
                           for job in (root / "jobs").glob("*"))}


class Sampler:
    def __init__(self, home: Path, proc: Path = Path("/proc")) -> None:
        self.home, self.proc = home, proc
        self.previous: tuple[int, int] | None = None
        self.series: list[float | None] = []

    def sample(self, now: float) -> dict[str, object]:
        fields = (self.proc / "stat").read_text().splitlines()[0].split()
        if fields[0] != "cpu" or len(fields) < 6:
            raise ValueError("invalid CPU counters")
        ticks = [int(value) for value in fields[1:9]]  # Guest time is already in user/nice.
        total, idle = sum(ticks), ticks[3] + ticks[4]
        cpu = None
        if self.previous:
            elapsed, resting = total - self.previous[0], idle - self.previous[1]
            if elapsed > 0 and 0 <= resting <= elapsed:
                cpu = round(100 * (elapsed - resting) / elapsed, 1)
        self.previous = total, idle
        memory = {line.split()[0].rstrip(":"): int(line.split()[1])
                  for line in (self.proc / "meminfo").read_text().splitlines()}
        used = memory["MemTotal"] - memory["MemAvailable"]
        disk = shutil.disk_usage(self.home)
        task = {"cpu": cpu if cpu is not None else "—",
                "load1": float((self.proc / "loadavg").read_text().split()[0]),
                "memoryGiB": round(used / 1024**2, 2), "memoryUsed": used / memory["MemTotal"],
                "diskFreeGiB": round(disk.free / 1024**3, 2), "diskUsed": disk.used / disk.total,
                "uptimeHours": round(float((self.proc / "uptime").read_text().split()[0]) / 3600, 2),
                **rbox_state(self.home, self.proc, now), **collect(self.home, now)}
        self.series = [*self.series, cpu][-60:]
        return {**task, "series": self.series}

    def gap(self) -> None:
        self.previous = None
        self.series = [*self.series, None][-60:]


def publication(task: dict[str, object], box_name: str) -> dict[str, object]:
    metrics = [("cpu", "CPU", "%"), ("load1", "Load 1", ""),
               ("memoryGiB", "Memory used", "GiB"), ("diskFreeGiB", "Disk free", "GiB"),
               ("uptimeHours", "Uptime", "hours"),
               ("waiting", "Waiting clients", ""), ("running", "Running jobs", ""),
               ("completed", "Completed (24h)", ""), ("queued", "Queued", "")]
    elements: dict[str, object] = {}
    properties: dict[str, object] = {}
    for key, label, unit in metrics:
        elements[key] = {"type": "Metric", "props": {"label": label, "unit": unit,
                         "value": {"$state": f"/task/{key}"}}, "children": []}
        properties[key] = {"type": ["number", "string"]}
    elements["lock"] = {"type": "Text", "props": {"text": {"$state": "/task/lock"}}, "children": []}
    properties["lock"] = {"type": "string"}
    for key, label in (("memoryUsed", "Memory used / total"), ("diskUsed", "Disk used / total")):
        elements[key] = {"type": "Progress", "props": {"label": label, "min": 0, "max": 1,
                         "value": {"$state": f"/task/{key}"}}, "children": []}
        properties[key] = {"type": "number", "minimum": 0, "maximum": 1}
    elements["series"] = {"type": "LineChart", "props": {"label": "CPU (last 60 samples)",
                          "unit": "%", "values": {"$state": "/task/series"}}, "children": []}
    properties["series"] = {"type": "array", "items": {"type": ["number", "null"]}, "maxItems": 60}
    elements["main"] = {"type": "Stack", "props": {"direction": "vertical"},
                        "children": list(elements)}
    return {"protocolVersion": 2, "taskKey": f"box-{box_name}", "title": box_name,
            "catalogId": "hiboss.panel", "catalogVersion": 1,
            "lifecycle": {"mode": "run", "expectedUpdateIntervalSeconds": INTERVAL, "ttlSeconds": TTL},
            "spec": {"root": "main", "elements": elements}, "initialState": {"task": task},
            "stateSchema": {"type": "object", "required": ["task"], "additionalProperties": False,
                            "properties": {"task": {"type": "object", "properties": properties,
                            "required": list(properties), "additionalProperties": False}}}}


def run(args: list[str], data: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["hiboss", *args], input=data, text=True, capture_output=True, timeout=25)


class Node:
    def __init__(self, home: Path, runner: Runner = run, proc: Path = Path("/proc")) -> None:
        self.home, self.proc, self.runner = home, proc, runner
        self.path = home / ".rbox/hiboss-node.json"
        self.sampler = Sampler(home, proc)
        self.ready = False
        self.takeovers: set[str] = set()
        self.swept: str | None = None

    def sweep(self, panel_id: str) -> None:
        self.swept = panel_id
        name = os.environ["RBOX_BOX_NAME"] if "RBOX_BOX_NAME" in os.environ else socket.gethostname()
        cursor = None
        try:
            while True:
                args = ["panel", "list", "--json"] + (["--cursor", cursor] if cursor else [])
                page = json.loads(self.call(args))
                for panel in page["panels"]:
                    if (panel.get("taskKey") != f"box-{name}" or panel.get("panelId") == panel_id
                            or panel.get("lifecycle", {}).get("taskState") != "running"):
                        continue
                    try:
                        self.call(["panel", "complete", panel["panelId"], "--title", "Superseded",
                                   "--message", f"Superseded by {panel_id}."])
                    except Exception as error:
                        print(f"hiboss-node: predecessor completion failed ({type(error).__name__})",
                              file=sys.stderr)
                cursor = page["nextCursor"]
                if cursor is None:
                    return
        except Exception as error:
            print(f"hiboss-node: sweep failed ({type(error).__name__})", file=sys.stderr)

    def call(self, args: list[str], data: str | None = None) -> str:
        result = self.runner(args, data)
        if result.returncode:
            raise RuntimeError(f"hiboss {args[0]} {args[1]} failed (exit {result.returncode})")
        return result.stdout

    def update(self, panel_id: str, task: dict[str, object]) -> None:
        data = json.dumps(task, allow_nan=False) + "\n"
        result = self.runner(["panel", "update", panel_id], data)
        if not result.returncode:
            return
        if "lease_conflict" in result.stderr and panel_id not in self.takeovers:
            for instruction in re.findall(r"`([^`]+)`", result.stderr):
                command = shlex.split(instruction)
                if (len(command) == 6 and command[:2] == ["hiboss", "panel"]
                        and command[2] in ("update", "stream") and command[3] == panel_id
                        and command[4] == "--takeover-epoch"
                        and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", command[5])):
                    self.takeovers.add(panel_id)
                    self.call(["panel", "state", panel_id])
                    self.call(command[1:], data)
                    return
        raise RuntimeError(f"hiboss panel update failed (exit {result.returncode})")

    def publish(self, cache: dict[str, object], boot: str, task: dict[str, object], now: float) -> str:
        if "publication" not in cache:
            name = os.environ["RBOX_BOX_NAME"] if "RBOX_BOX_NAME" in os.environ else socket.gethostname()
            cache.update({"bootId": boot, "publication": publication(task, name)})
            save(self.path, cache)
        with tempfile.TemporaryDirectory() as directory:
            document = Path(directory) / "panel.json"
            document.write_text(json.dumps(cache["publication"], allow_nan=False))
            self.call(["panel", "validate", str(document)])
            receipt = json.loads(self.call(["panel", "publish", str(document), "--run-id", boot]))
        panel_id = receipt.get("panelId") if isinstance(receipt, dict) else None
        if not isinstance(panel_id, str) or not panel_id:
            raise RuntimeError("hiboss publish receipt has no panelId")
        cache.update({"panelId": panel_id, "renewedAt": now,
                      "definition": fingerprint(cache["publication"])})
        cache.pop("publication", None)
        save(self.path, cache)
        self.sweep(panel_id)
        return panel_id

    def tick(self, now: float) -> None:
        cache = read(self.path)
        boot = (self.proc / "sys/kernel/random/boot_id").read_text().strip()
        if not boot:
            raise ValueError("missing boot id")
        try:
            task = self.sampler.sample(now)
        except (OSError, ValueError, KeyError, IndexError, ZeroDivisionError):
            self.sampler.gap()
            raise
        if not self.ready:
            self.call(["hook", "session-start"])
            self.ready = True
        panel_id = cache.get("panelId")
        if cache.get("bootId") != boot:
            if isinstance(panel_id, str) and panel_id:
                self.call(["panel", "complete", panel_id, "--title", "Box rebooted",
                           "--message", "Previous boot ended."])
            cache, panel_id = {}, None
            save(self.path, cache)
        if not isinstance(panel_id, str) or not panel_id:
            panel_id = self.publish(cache, boot, task, now)
        name = os.environ["RBOX_BOX_NAME"] if "RBOX_BOX_NAME" in os.environ else socket.gethostname()
        document = publication(task, name)
        if cache.get("definition") != fingerprint(document):
            replace(self.call, panel_id, document, now)
            cache["definition"] = fingerprint(document)
            save(self.path, cache)
        if self.swept != panel_id:
            self.sweep(panel_id)
        renewed = cache.get("renewedAt", 0)
        if not isinstance(renewed, (int, float)) or now < renewed or now - renewed >= RENEW_INTERVAL:
            self.call(["panel", "renew", panel_id, "--ttl", str(TTL)])
            cache["renewedAt"] = now
            save(self.path, cache)
        self.update(panel_id, task)

    def loop(self) -> None:
        while True:
            started = time.monotonic()
            try:
                self.tick(time.time())
            except Exception as error:
                # CLI output and exception values may contain credentials; never echo them.
                print(f"hiboss-node: tick failed ({type(error).__name__}); retrying", file=sys.stderr)
            time.sleep(max(0, INTERVAL - (time.monotonic() - started)))


def main() -> None:
    home = Path.home()
    os.chdir(home)
    (home / ".rbox").mkdir(exist_ok=True, mode=0o700)
    with (home / ".rbox/hiboss-node.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        Node(home).loop()


if __name__ == "__main__":
    main()
