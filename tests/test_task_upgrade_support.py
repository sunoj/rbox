# Private runtime fixtures for real-process coordinator upgrade regressions.
# Uses copied stdlib runtimes, SQLite and gated agents; never reads box configuration.
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Callable

from process_support import FixtureCase, cleanup_homes
from rbox.tasks import worker
from rbox.tasks.files import boot_id, durable_write
from rbox.tasks.model import Spec
from rbox.tasks.store import Store

HASH = "d" * 64
A, B, C = (character * 32 for character in "cba")
SOURCE = Path(worker.__file__).resolve().parents[1]
AGENT = '''# Gated attempt fixture using real transitions and exclusive log custody.
# No command execution, transport, admission or real configuration.
import json, os, sys
from pathlib import Path
from threading import Event
from rbox.tasks.custody import log_writer
from rbox.tasks.files import boot_id, durable_write, process_start
from rbox.tasks.store import Store

root = Path.home() / '.rbox/inbox'
database = Store(root / 'tasks.sqlite')
_, key, token = sys.argv[1:]
directory = root / 'objects' / key
with log_writer(directory) as lease:
    assert lease is not None
    assert database.transition(key, token, ('PREPARING',), 'PREPARING',
        pid=os.getpid(), boot=boot_id(), start=process_start(os.getpid()))
    for state, before, gate in (('STARTING', 'PREPARING', 'start'),
                                ('RUNNING', 'STARTING', 'run')):
        while not (directory / gate).exists():
            Event().wait(0.1)
        assert database.transition(key, token, (before,), state)
    while not (directory / 'finish').exists():
        Event().wait(0.1)
    durable_write(directory / 'completion.json', json.dumps(
        {'token': token, 'code': 0, 'launched': True}).encode())
database.settle(key, token)
'''
CLAIM = '''    with (root / 'claims').open('a') as stream:
        stream.write(json.dumps({'task': record.spec.id,
            'runtime': str(Path(__file__).resolve().parents[2]), 'pid': os.getpid()}) + '\\n')
'''
EXIT_HISTORY = '''original_diagnostic = diagnostic
def diagnostic(root: Path, code: int | None, delay: int) -> None:
    original_diagnostic(root, code, delay)
    with (root / 'restart-delays').open('a') as stream:
        stream.write((root / 'coordinator-exit.json').read_text() + '\\n')
'''


class UpgradeFixture(FixtureCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="rbox-unit-")).resolve()
        self.root = self.home / ".rbox/inbox"
        self.processes: list[subprocess.Popen[bytes]] = []
        self.addCleanup(cleanup_homes, self.home, (self.home,), self.processes)
        self.database = Store(self.root / "tasks.sqlite")
        self.addCleanup(self.stop_processes)
        self.generation = boot_id() if sys.platform == "linux" else "fixture-boot"
        self.spec = Spec(A, "box-a", "builder", "demo", "e" * 40, ("true",), (), 1, HASH, 0, 1)

    def runtime(self, key: str, crash: str = "") -> Path:
        runtime = self.root / "objects" / key / "runtime"
        shutil.copytree(SOURCE, runtime / "rbox", ignore=shutil.ignore_patterns("__pycache__"))
        revision = os.environ.get("RBOX_TEST_BASELINE")
        if revision:
            for module in ("tasks/worker.py", "tasks/receive.py", "tasks/client.py"):
                data = subprocess.check_output(["git", "show", f"{revision}:rbox/{module}"])
                (runtime / "rbox" / module).write_bytes(data)
        path = runtime / "rbox/tasks/worker.py"
        source = path.read_text().replace("    token = uuid.uuid4().hex\n", CLAIM +
                                          "    token = uuid.uuid4().hex\n")
        if revision:
            source = source.replace("STOP = Event()", '''original_write = durable_write
def durable_write(path: Path, data: bytes) -> None:
    if path.name == 'coordinator-exit.json':
        with (path.parent / 'restart-delays').open('a') as stream:
            stream.write(data.decode() + '\\n')
    original_write(path, data)
\nSTOP = Event()''')
        if crash:
            source = source.replace('    database = Store(root / "tasks.sqlite")\n', crash, 1)
        path.write_text(source)
        (runtime / "rbox/tasks/agent.py").write_text(AGENT)
        launcher = runtime / "rbox/launcher/supervisor.py"
        launcher.write_text(launcher.read_text().replace('if __name__ == "__main__":',
                                                        EXIT_HISTORY + '\nif __name__ == "__main__":'))
        if sys.platform != "linux":
            launcher.write_text(launcher.read_text().replace('        service_identity(root)\n', ''))
            path = runtime / "rbox/tasks/files.py"
            path.write_text(path.read_text().replace(
                'return Path("/proc/sys/kernel/random/boot_id").read_text().strip()',
                'return "fixture-boot"'))
        return runtime

    def accept(self, key: str) -> None:
        # publish exercises the receiver's real accept transaction after durable extraction.
        from rbox.delivery.admission import publish
        staging = self.home / ("upload-" + key)
        staging.mkdir(exist_ok=True)
        spec = replace(self.spec, id=key)
        durable_write(self.root / "objects" / key / "digest", HASH.encode())
        durable_write(self.root / "objects" / key / "spec.json", spec.encode().encode())
        publish(self.root, staging, spec, HASH, self.generation)

    def spawn(self, runtime: Path, operation: str = "supervise") -> subprocess.Popen[bytes]:
        environment = worker.environment(runtime)
        environment.update(HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        entry = ["-I", str(runtime / "rbox/launcher/supervisor.py")]
        if operation != "supervise" or os.environ.get("RBOX_TEST_BASELINE"):
            entry = ["-P", "-m", "rbox.tasks.worker", operation]
        process = worker.runner.spawn([sys.executable, *entry],
                                      output=self.root / "fixture.log", env=environment)
        self.processes.append(process)
        return process

    def stop_processes(self) -> None:
        # Supervisors terminate coordinators through their own Popen handles.
        for directory in (self.root / "objects").iterdir():
            self.release(directory.name, "start", "run", "finish")
        for process in reversed(self.processes):
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=30)
        self.wait_for(lambda: all(record.state == "QUEUED" for record in self.database.active()),
                      "fixture agents released their custody")

    def wait_for(self, predicate: Callable[[], object], description: str) -> object:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            Event().wait(0.1)
        log = self.root / "worker.log"
        self.fail(f"Timed out: {description}; " + (log.read_text() if log.exists() else "no worker log"))

    def json_file(self, name: str) -> dict[str, object]:
        path = self.root / name
        return json.loads(path.read_bytes()) if path.exists() else {}

    def claims(self) -> list[dict[str, object]]:
        path = self.root / "claims"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def exit_history(self) -> list[dict[str, object]]:
        path = self.root / "restart-delays"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def state(self, key: str, state: str) -> None:
        self.wait_for(lambda: self.database.get(key).state == state, f"{key}: {state}")

    def release(self, key: str, *gates: str) -> None:
        for gate in gates:
            durable_write(self.root / "objects" / key / gate, b"ready")

    def finish(self, key: str) -> None:
        self.release(key, "start", "run", "finish")
        self.state(key, "SUCCEEDED")

    def wait_claims(self, count: int) -> list[dict[str, object]]:
        self.wait_for(lambda: len(self.claims()) >= count, f"{count} claims")
        return self.claims()
