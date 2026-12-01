# Mixed-version receiver and supervisor regressions using real processes and SQLite inboxes.
# Archived 52353ea runtimes and gated agents stay in private fixture homes without transport.
import io
import runpy
import subprocess
import tarfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox.tasks import receive
from rbox.tasks.files import durable_write
from test_task_upgrade_support import A, B, C, AGENT, CLAIM, SOURCE, UpgradeFixture

LEGACY = "52353ea"


def legacy_available() -> bool:
    probe = subprocess.run(["git", "cat-file", "-e", LEGACY + "^{commit}"], cwd=SOURCE.parent,
                           capture_output=True, check=False)
    return probe.returncode == 0


@unittest.skipUnless(legacy_available(), f"needs commit {LEGACY} in history; shallow checkouts lack it")
class CompatibilityTests(UpgradeFixture):
    def legacy_runtime(self, key: str) -> Path:
        runtime = self.runtime(key)
        archive = subprocess.check_output(["git", "archive", LEGACY, "rbox"], cwd=SOURCE.parent)
        with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
            for member in stream:
                if not member.isfile():
                    continue
                source = stream.extractfile(member)
                assert source is not None
                target = runtime / member.name
                target.parent.mkdir(parents=True, exist_ok=True)
                with source:
                    target.write_bytes(source.read())
        (runtime / "rbox/launcher/supervisor.py").unlink()
        path = runtime / "rbox/tasks/worker.py"
        path.write_text(path.read_text().replace("    token = uuid.uuid4().hex\n",
                                                CLAIM + "    token = uuid.uuid4().hex\n"))
        (runtime / "rbox/tasks/agent.py").write_text(AGENT)
        # Preserve the existing fixture's synthetic boot identity on non-Linux hosts.
        if self.generation == "fixture-boot":
            path = runtime / "rbox/tasks/files.py"
            path.write_text(path.read_text().replace(
                'return Path("/proc/sys/kernel/random/boot_id").read_text().strip()',
                'return "fixture-boot"'))
        return runtime

    def kick(self, receiver: Path) -> subprocess.Popen[bytes]:
        spawn = subprocess.Popen

        def tracked(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
            process = spawn(*args, **kwargs)
            self.processes.append(process)
            return process

        with patch.object(Path, "home", return_value=self.home), \
                patch.object(receive.subprocess, "Popen", side_effect=tracked):
            endpoint = runpy.run_path(str(receiver / "rbox/tasks/receive.py"))
            endpoint["kick"](self.root, receiver)
        return self.processes[-1]

    def test_new_receiver_selects_52353ea_runtime_without_launcher(self) -> None:
        legacy = self.legacy_runtime(A)
        self.accept(A)
        current = self.runtime(B)  # Extracted but unaccepted: must not win runtime selection.
        self.assertFalse((legacy / "rbox/launcher/supervisor.py").exists())
        service = self.kick(current)
        self.wait_claims(1)
        self.assertEqual(self.json_file("supervisor.json")["runtime"], str(legacy))
        contender = self.kick(current)
        self.assertEqual(contender.wait(timeout=30), 0)
        self.finish(A)
        self.assertEqual(self.database.get(A).attempts, 1)
        self.assertEqual(self.claims()[0]["runtime"], str(legacy))
        self.assertIsNone(service.poll())

    def test_52353ea_receiver_selects_current_runtime_and_same_singleton_launcher(self) -> None:
        legacy = self.legacy_runtime(A)
        self.accept(A)
        current = self.runtime(B)
        self.accept(B)
        service = self.kick(legacy)
        self.wait_claims(1)
        self.assertEqual(self.json_file("coordinator.json")["runtime"], str(current))
        self.assertTrue((self.root / "coordinator-heartbeat").exists())
        contender = self.kick(current)
        self.assertEqual(contender.wait(timeout=30), 0)
        contender = self.kick(legacy)
        self.assertEqual(contender.wait(timeout=30), 0)
        self.finish(A)
        self.finish(B)
        self.assertEqual([item["runtime"] for item in self.wait_claims(2)], [str(current)] * 2)
        self.assertEqual([self.database.get(key).attempts for key in (A, B)], [1, 1])
        self.assertIsNone(service.poll())

    def test_legacy_entry_locks_before_dependencies_and_backs_off_import_failure(self) -> None:
        legacy = self.legacy_runtime(A)
        self.accept(A)
        self.database.update(A, state="NOT_STARTED")
        current = self.runtime(B)
        self.accept(B)
        # Both package initialization and worker dependencies must wait until after the lock.
        for module in ("config.py", "tasks/store.py"):
            durable_write(current / "rbox" / module, b"raise RuntimeError('fixture import failure')\n")
        service = self.kick(legacy)
        self.wait_for(lambda: len(self.exit_history()) >= 3, "legacy entry recorded restart backoff")
        self.assertEqual([item["delay"] for item in self.exit_history()[:3]], [1, 2, 4])
        self.assertEqual([item["code"] for item in self.exit_history()[:3]], [1, 1, 1])
        for receiver in (legacy, current):
            contender = self.kick(receiver)
            self.assertEqual(contender.wait(timeout=30), 0)
        self.assertEqual(self.database.get(B).attempts, 0)
        corrected = self.runtime(C)
        self.accept(C)
        self.wait_for(lambda: self.json_file("coordinator.json").get("runtime") == str(corrected),
                      "same launcher adopted corrected runtime")
        self.database.update(B, state="NOT_STARTED")
        self.finish(C)
        self.assertIsNone(service.poll())
