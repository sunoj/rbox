# Remote-only Linux installation and daemon acceptance checks in a private mount namespace.
# Run with unshare --mount --propagation private; stdlib, root and util-linux required.
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from process_support import FixtureCase, stop_homes
from rbox import ensure, hiboss
from rbox.config import Box, BoxName

FAKE_CLI = '''#!/usr/bin/python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
data = sys.stdin.read() if args[1] in ('update', 'stream') else ''
config = json.loads((Path.home() / '.config/hiboss/config.json').read_text())
assert config['key'] == 'synthetic-box-key'
assert os.environ['HIBOSS_PROJECT'] == 'rbox'
if args[1] == 'publish':
    document = json.loads(Path(args[2]).read_text())
    assert document['title'] == 'box-a'
    assert document['taskKey'] == 'box-box-a'
    assert document['spec']['elements']['lock'] == {
        'type': 'Text', 'props': {'text': {'$state': '/task/lock'}}, 'children': []}
with open(os.environ['NODE_LOG'], 'a') as stream:
    stream.write(json.dumps({'args': args, 'data': data, 'uid': os.getuid()}) + '\\n')
print(json.dumps({'panelId': 'panel-a'}))
'''


def command(*args: str, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(args, capture_output=True, **kwargs)
    if result.returncode:
        raise AssertionError(f"{args[0]} failed (exit {result.returncode})")
    return result


class RemoteNodeTests(FixtureCase):
    @classmethod
    def setUpClass(cls) -> None:
        if sys.platform != "linux" or os.geteuid() != 0 or os.environ.get("RBOX_REMOTE_E2E") != "1":
            raise unittest.SkipTest("Run on an authorized remote Linux box as root "
                                    "in a private mount namespace")
        if os.readlink("/proc/self/ns/mnt") == os.readlink("/proc/1/ns/mnt"):
            raise RuntimeError("A private mount namespace is required")
        cls.root = Path(tempfile.mkdtemp(prefix="rbox-node-e2e-"))
        cls.homes: list[Path] = []
        cls.mounts: list[str] = []
        cls.addClassCleanup(cls.cleanup)
        cls.root.chmod(0o755)
        for name, target in (("bin", "/usr/local/bin"), ("root", "/root")):
            directory = cls.root / name
            directory.mkdir()
            command("mount", "--bind", str(directory), target)
            cls.mounts.append(target)

    @classmethod
    def cleanup(cls) -> None:
        stop_homes(cls.homes)
        for target in reversed(cls.mounts):
            command("umount", target)
        shutil.rmtree(cls.root)

    def setUp(self) -> None:
        Path("/root/.config/hiboss/config.json").unlink(missing_ok=True)
        self.home = self.root / self._testMethodName
        self.mac = self.home / "mac"
        self.homes.extend((self.home, self.mac))
        self.addCleanup(self.stop_supervisor)
        self.home.mkdir()
        self.uid = pwd.getpwnam("nobody").pw_uid
        os.chown(self.home, self.uid, -1)
        self.tools = self.home / "tools"
        self.tools.mkdir()
        self.log = self.home / "node.log"
        self.executable("getent", '#!/bin/sh\nprintf "nobody:x:65534:65534::%s:/bin/sh\\n" "$NODE_HOME"\n')
        self.environment = {**os.environ, "HOME": str(self.home), "NODE_HOME": str(self.home),
                            "NODE_LOG": str(self.log),
                            "PATH": f"{self.tools}:/usr/local/bin:/usr/sbin:/usr/bin:/bin"}
        self.box = Box(BoxName("box-a"), user="nobody")
        self.key = self.mac / ".config/rbox/hiboss/box-a.key"
        self.key.parent.mkdir(parents=True)
        self.binary = self.mac / "hiboss"
        self.binary.write_text(FAKE_CLI)

    def stop_supervisor(self) -> None:
        stop_homes((self.home, self.mac))
        self.homes.remove(self.home)
        self.homes.remove(self.mac)

    def supervisor(self) -> int:
        path = self.home / ".rbox/hiboss-node.pid"
        pid = int(path.read_text())
        os.kill(pid, 0)
        self.assertEqual(os.getpgid(pid), pid)
        self.assertEqual(path.stat().st_uid, self.uid)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(Path(f"/proc/{pid}").stat().st_uid, self.uid)
        return pid

    def assert_stopped(self, pid: int) -> None:
        for path in Path("/proc").glob("[0-9]*/stat"):
            try:
                fields = path.read_text().rsplit(") ", 1)[1].split()
            except FileNotFoundError:
                continue
            self.assertFalse(int(fields[2]) == pid and fields[0] != "Z")

    def executable(self, name: str, source: str) -> None:
        path = self.tools / name
        path.write_text(source)
        path.chmod(0o755)

    def install(self, *, shipped: bool = True, force: bool = False, succeeds: bool = True,
                producer: bytes | None = None) -> bytes:
        if shipped:
            self.key.write_text("synthetic-box-key\n")
            self.key.chmod(0o600)
        else:
            self.key.unlink(missing_ok=True)
        with patch.object(Path, "home", return_value=self.mac):
            settings = hiboss.Settings("https://hiboss.example.com", self.binary)
            node = hiboss.environment(settings, self.box.name)
        assert node is not None
        if producer is not None:
            node = hiboss.Environment({**node.files, "hiboss-node.py": producer})
        self.stamp = ensure.stamp(self.box, node)
        with patch.object(ensure, "script", return_value=b": # fixture role\n"):
            wrapper = ensure.bootstrap(self.box, self.stamp, force, node=True)
        script = self.home / "bootstrap.sh"
        script.write_bytes(wrapper)
        result = subprocess.run(["bash", str(script)], input=hiboss.payload(node),
                                env=self.environment, timeout=30, capture_output=True)
        self.assertNotIn(b"synthetic-box-key", result.stdout + result.stderr)
        self.assertNotIn(b"synthetic-old-key", result.stdout + result.stderr)
        if not succeeds:
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(b"ensure complete\n", result.stdout)
            self.assertFalse((self.home / ".rbox/stamp").exists())
            return result.stdout
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertIn(b"ensure complete\n", result.stdout)
        self.assertEqual((self.home / ".rbox/stamp").read_text().strip(), self.stamp)
        return result.stdout

    def root_config(self) -> Path:
        path = Path("/root/.config/hiboss/config.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"server":"https://old.example.com","key":"synthetic-old-key"}')
        return path

    def test_shipped_config_takes_precedence_over_root_identity(self) -> None:
        previous = self.root_config()
        self.install()
        config = self.home / ".config/hiboss/config.json"
        self.assertTrue(previous.exists())
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(config.stat().st_uid, self.uid)
        self.assertEqual(json.loads(config.read_text())["key"], "synthetic-box-key")
        previous_pid = self.supervisor()
        environment = Path(f"/proc/{previous_pid}/environ").read_bytes().split(b"\0")
        for setting in (f"HOME={self.home}", "PATH=/usr/local/bin:/usr/bin:/bin",
                        "RBOX_BOX_NAME=box-a", "HIBOSS_PROJECT=rbox"):
            self.assertIn(setting.encode(), environment)
        log = self.home / ".rbox/hiboss-node.log"
        self.assertEqual(log.stat().st_uid, self.uid)
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        config.unlink()
        self.install(force=True)
        self.assertTrue(config.exists())
        self.assertNotEqual(self.supervisor(), previous_pid)
        self.assert_stopped(previous_pid)

    def test_migration_without_a_shipped_config_and_existing_user_config(self) -> None:
        previous = self.root_config()
        self.install(shipped=False)
        config = self.home / ".config/hiboss/config.json"
        self.assertEqual(json.loads(config.read_text())["key"], "synthetic-old-key")
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(config.stat().st_uid, self.uid)
        self.assertFalse(previous.exists())
        self.supervisor()
        self.install(shipped=False, force=True)
        self.assertEqual(json.loads(config.read_text())["key"], "synthetic-old-key")
        previous = self.root_config()
        self.install(force=True)
        self.assertTrue(previous.exists())
        self.assertEqual(json.loads(config.read_text())["key"], "synthetic-box-key")

    def test_no_identity_installs_files_and_later_key_starts_supervisor(self) -> None:
        output = self.install(shipped=False)
        self.assertEqual(output.count(b"box-a has no HiBoss identity\n"), 1)
        self.assertFalse((self.home / ".config/hiboss/config.json").exists())
        for name in ("hiboss", "hiboss-node.py"):
            self.assertEqual((Path("/usr/local/bin") / name).stat().st_mode & 0o777, 0o755)
        self.assertFalse((self.home / ".rbox/hiboss-node.pid").exists())
        without_key = self.stamp
        self.assertIn(b"already ensured (no-op)", self.install(shipped=False))
        self.assertFalse((self.home / ".rbox/hiboss-node.pid").exists())
        self.install()
        self.assertNotEqual(self.stamp, without_key)
        config = self.home / ".config/hiboss/config.json"
        self.assertEqual(json.loads(config.read_text())["key"], "synthetic-box-key")
        pid = self.supervisor()
        config.unlink()
        self.install(shipped=False, force=True)
        self.assertFalse((self.home / ".rbox/hiboss-node.pid").exists())
        self.assert_stopped(pid)

    def observations(self) -> list[dict[str, object]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def wait_updates(self, count: int, timeout: int) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if sum(record["args"][1] == "update" for record in self.observations()) >= count:
                return
            time.sleep(0.1)
        self.fail("Timed out waiting for node updates")

    def test_stale_pid_is_ignored_and_dead_supervisor_fails_ensure(self) -> None:
        directory = self.home / ".rbox"
        directory.mkdir()
        (directory / "hiboss-node.pid").write_text(str(int(Path("/proc/sys/kernel/pid_max").read_text()) + 1))
        self.install()
        previous_pid = self.supervisor()
        launcher = Path("/usr/local/bin/nohup")
        launcher.write_text('#!/bin/sh\necho "$$" > "$HOME/.rbox/hiboss-node.pid"\nexit 0\n')
        launcher.chmod(0o755)
        self.addCleanup(launcher.unlink)
        self.install(force=True, succeeds=False)
        self.assert_stopped(previous_pid)

    def test_supervisor_restarts_after_success_and_failure_with_30_second_delay(self) -> None:
        producer = b'''import json, os, time
from pathlib import Path
path = Path(os.environ['NODE_LOG'])
count = len(path.read_text().splitlines()) if path.exists() else 0
with path.open('a') as stream:
    stream.write(json.dumps({'time': time.monotonic(), 'uid': os.getuid()}) + '\\n')
raise SystemExit(count % 2)
'''
        self.install(producer=producer)
        pid = self.supervisor()
        deadline = time.monotonic() + 65
        while len(self.observations()) < 3 and time.monotonic() < deadline:
            time.sleep(0.1)
        records = self.observations()
        self.assertEqual(len(records), 3)
        self.assertEqual(self.supervisor(), pid)
        self.assertTrue(all(record["uid"] == self.uid for record in records))
        for first, second in zip(records, records[1:]):
            self.assertGreaterEqual(second["time"] - first["time"], 30)

    def test_daemon_runs_unprivileged_updates_each_minute_and_reuses_card(self) -> None:
        self.install()
        self.wait_updates(2, 70)
        self.supervisor()
        command("flock", "-n", str(self.home / ".rbox/lock"), "true")
        self.install(force=True)
        self.wait_updates(3, 10)
        records = self.observations()
        self.assertTrue(all(record["uid"] == self.uid for record in records))
        self.assertEqual(sum(record["args"][1] == "publish" for record in records), 1)
        tasks = [json.loads(record["data"]) for record in records if record["args"][1] == "update"]
        self.assertEqual(tasks[0]["series"], [None])
        self.assertIsInstance(tasks[1]["cpu"], (int, float))
        self.assertEqual(len(tasks[1]["series"]), 2)


if __name__ == "__main__":
    unittest.main()
