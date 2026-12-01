# Frozen-runtime import regressions with a checkout containing a hostile decoy rbox package.
# Runs only stdlib fixture modules and real journal callbacks; no box or submitted command.
from shell_support import run_script
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from rbox import runner
from rbox.launcher import supervisor
from rbox.results import sender
from rbox.tasks import agent, receive, worker
from rbox.tasks.files import durable_write
from rbox.tasks.model import Spec
from rbox.tasks.store import Store

KEY = "a" * 32
HASH = "b" * 64


class RuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / ".rbox/inbox"
        self.database = Store(self.root / "tasks.sqlite")
        spec = Spec(KEY, "box-a", "builder", "demo", "c" * 40, ("true",), (), 1, HASH, 0, 1)
        with patch("rbox.tasks.store.boot_id", return_value="boot-a"):
            self.database.accept(spec, HASH, "QUEUED", "boot-a")
        self.database.transition(KEY, "", ("QUEUED",), "PREPARING", token="original")
        self.runtime = self.root / "objects" / KEY / "runtime"
        self.decoy = self.home / "checkout"
        durable_write(self.decoy / "rbox/__init__.py", b"raise RuntimeError('decoy imported')\n")
        self.launches: list[tuple[list[str], dict[str, str]]] = []

    def test_checkout_cannot_shadow_real_callbacks_after_payload_application(self) -> None:
        source = Path(agent.__file__).resolve().parents[1]
        shutil.copytree(source, self.runtime / "rbox", ignore=shutil.ignore_patterns("__pycache__"))
        environment = worker.environment(self.runtime)
        environment.update(HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        record = self.database.get(KEY)
        for operation, suffix in (("guard", ""), ("start", ""), ("running", ""), ("finish", " 7 1")):
            result = run_script(agent.callback(operation, record) + suffix,
                                cwd=self.decoy, env=environment)
            self.assertEqual(result.code, 0, result.stderr.decode())
        self.assertEqual(self.database.get(KEY).state, "RUNNING")
        self.assertTrue(self.database.settle(KEY, "original"))
        self.assertEqual(self.database.get(KEY).state, "FAILED")
        self.assertEqual(self.database.get(KEY).command_exit, 7)

    def fixtures(self) -> None:
        for package in ("", "tasks", "results"):
            durable_write(self.runtime / "rbox" / package / "__init__.py", b"# Fixture package.\n")
        for module in ("tasks/agent.py", "tasks/worker.py", "launcher/supervisor.py", "results/sender.py"):
            durable_write(self.runtime / "rbox" / module,
                          b"import json, os, sys\nfrom pathlib import Path\n"
                          b"Path(os.environ['HOME'], 'origin.json').write_text(\n"
                          b"    json.dumps({'file': __file__, 'args': sys.argv[1:]}))\n")

    def capture(self, argv: list[str], *, output: Path, env: dict[str, str]) -> Mock:
        self.launches.append((argv, env))
        return Mock(poll=Mock(return_value=0), returncode=0)

    def capture_service(self, argv: list[str], *, env: dict[str, str], **kwargs: object) -> Mock:
        self.launches.append((argv, env))
        return Mock(poll=Mock(return_value=0), returncode=0)

    def verify_launches(self, expected: list[str]) -> None:
        self.assertEqual(len(self.launches), len(expected))
        for (argv, environment), module in zip(self.launches, expected):
            environment = {**environment, "HOME": str(self.home), "PYTHONDONTWRITEBYTECODE": "1"}
            result = runner.run(argv, cwd=self.decoy, env=environment)
            self.assertEqual(result.code, 0, result.stderr.decode())
            origin = json.loads((self.home / "origin.json").read_text())
            self.assertEqual(Path(origin["file"]).resolve(), (self.runtime / "rbox" / module).resolve())

    def test_attempt_launcher_uses_its_frozen_runtime_from_a_decoy_checkout(self) -> None:
        self.fixtures()
        with patch.object(Path, "home", return_value=self.home), \
                patch.object(worker.runner, "spawn", side_effect=self.capture):
            worker.spawn_attempt(self.root, self.database.get(KEY), "original")
        self.verify_launches(["tasks/agent.py"])

    def test_receiver_kicks_both_supervisors_from_the_frozen_runtime(self) -> None:
        self.fixtures()
        durable_write(self.runtime.parent / "callback.json", b"{}")
        with patch.object(Path, "home", return_value=self.home), \
                patch.object(receive.subprocess, "Popen", side_effect=self.capture_service):
            receive.kick(self.root, self.runtime)
        self.verify_launches(["launcher/supervisor.py", "results/sender.py"])

    def test_supervisors_restart_only_modules_from_their_frozen_runtime(self) -> None:
        self.fixtures()
        stop = Mock(is_set=Mock(side_effect=lambda: bool(self.launches)))
        with patch.object(Path, "home", return_value=self.home), \
                patch.object(supervisor, "stopped", stop.is_set), \
                patch.object(supervisor, "pause", stop.wait), \
                patch.object(supervisor.subprocess, "Popen", side_effect=self.capture_service):
            supervisor.supervise(self.root)
        self.verify_launches(["tasks/worker.py"])
        self.launches.clear()
        with patch.object(Path, "home", return_value=self.home), \
                patch.object(sender, "__file__", str(self.runtime / "rbox/results/sender.py")), \
                patch.object(sender, "service_identity"), patch.object(sender, "stopped", stop.is_set), \
                patch.object(sender, "pause", stop.wait), \
                patch.object(sender.runner, "spawn", side_effect=self.capture):
            sender.supervise(self.root)
        self.verify_launches(["results/sender.py"])
