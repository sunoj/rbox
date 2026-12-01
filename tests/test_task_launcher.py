# Real-process launch isolation and stale coordinator replacement with a real SQLite inbox.
# Private copied runtimes use gated loops and injectable clocks; no network or real configuration.
import json
import os
import runpy
import signal
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from rbox.tasks import receive, worker
from rbox.tasks.files import durable_write
from test_task_upgrade_support import A, B, C, HASH, UpgradeFixture

MONITOR = '''original_monotonic = time.monotonic
def fixture_clock() -> float:
    elapsed = Path.home() / '.rbox/inbox/elapsed'
    return original_monotonic() + (float(elapsed.read_text()) if elapsed.exists() else 0)
time.monotonic = fixture_clock
original_replace = replace_idle
def replace_idle(root: Path, runtime: Path, started: float, child: subprocess.Popen[bytes]) -> None:
    original_replace(root, runtime, started, child)
    with closing(sqlite3.connect(root / 'tasks.sqlite')) as connection:
        latest = newest_runtime(connection, root)
    with (root / 'checks').open('a') as stream:
        stream.write(json.dumps({'pid': child.pid, 'newest': str(latest)}) + '\\n')
'''
FREEZE = '''        if (root / 'freeze').exists():
            if (root / 'ignore-term').exists():
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            durable_write(root / 'blocked', b'ready')
            while not (root / 'unfreeze').exists() and not stopped():
                pause(0.1)
'''
SLOW = '''        if (root / 'slow').exists():
            durable_write(root / 'blocked', b'ready')
            if not (root / 'unfreeze').exists():
                pause(1)
                continue
'''


class LauncherTests(UpgradeFixture):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(lambda: durable_write(self.root / 'unfreeze', b'ready'))

    def monitored_runtime(self, key: str, loop: str = "") -> Path:
        runtime = self.runtime(key)
        launcher = runtime / 'rbox/launcher/supervisor.py'
        launcher.write_text(launcher.read_text().replace('if __name__ == "__main__":',
                                                        MONITOR + '\nif __name__ == "__main__":'))
        if loop:
            path = runtime / 'rbox/tasks/worker.py'
            source = path.read_text().replace('        records = database.active()\n',
                                              loop + '        records = database.active()\n', 1)
            path.write_text(source)
        return runtime

    def query(self, key: str) -> dict[str, object]:
        runtime = self.root / 'objects' / key / 'runtime'
        # Run the frozen receiver as a file, exactly as a standalone endpoint, never argv source.
        environment = {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}
        result = worker.runner.run([sys.executable, '-I', str(runtime / 'rbox/tasks/receive.py'),
                                    'inspect', key, HASH, '0', '', 'LOCAL_PENDING', 'kick'], env=environment)
        self.assertEqual(result.code, 0, result.stderr.decode())
        return json.loads(result.stdout)

    def kick(self, runtime: Path) -> subprocess.Popen[bytes]:
        spawn = subprocess.Popen

        def tracked(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
            process = spawn(*args, **kwargs)
            self.processes.append(process)
            return process

        with patch.object(Path, 'home', return_value=self.home), \
                patch.object(receive.subprocess, 'Popen', side_effect=tracked):
            endpoint = runpy.run_path(str(runtime / 'rbox/tasks/receive.py'))
            endpoint['kick'](self.root, runtime)
        return self.processes[-1]

    def checks(self) -> list[dict[str, object]]:
        path = self.root / 'checks'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def checked(self, runtime: Path, pid: int) -> None:
        self.wait_for(lambda: any(item == {'pid': pid, 'newest': str(runtime)} for item in self.checks()),
                      'supervisor inspected the original child after new acceptance')

    def test_import_broken_launch_queries_keep_one_process_and_later_c_recovers(self) -> None:
        runtime_a = self.runtime(A)
        self.accept(A)
        runtime_b = self.runtime(B)
        self.accept(B)
        durable_write(runtime_b / 'rbox/__init__.py', b"raise RuntimeError('fixture import failure')\n")
        launcher = self.kick(runtime_a)
        self.wait_for(lambda: self.json_file('coordinator-exit.json'), 'launcher recorded import exit')
        self.assertIsNone(launcher.poll())
        for _ in range(4):
            self.assertEqual(self.query(B)['coordinator_exit']['code'], 1)
            contender = self.kick(runtime_a)
            self.assertEqual(contender.wait(timeout=30), 0)
        self.assertEqual(sum(process.poll() is None for process in self.processes), 1)
        self.assertEqual(self.exit_history()[0]['delay'], 1)
        runtime_c = self.runtime(C)
        self.accept(C)
        self.wait_for(lambda: self.json_file('coordinator.json').get('runtime') == str(runtime_c),
                      'same launcher selected corrected runtime')
        self.finish(A)
        self.state(B, 'NOT_STARTED')
        self.finish(C)
        self.assertIsNone(launcher.poll())

    def test_missing_heartbeat_import_hang_has_grace_and_newer_runtime_replaces_it(self) -> None:
        runtime_a = self.monitored_runtime(A)
        self.accept(A)
        self.database.update(A, state='NOT_STARTED')
        durable_write(runtime_a / 'rbox/__init__.py',
                      b"from threading import Event\nEvent().wait()\n")
        launcher = self.kick(runtime_a)
        self.wait_for(lambda: self.checks(), 'supervisor holds hung import handle')
        pid = self.checks()[0]['pid']
        runtime_b = self.runtime(B)
        self.accept(B)
        self.checked(runtime_b, pid)
        self.assertFalse((self.root / 'coordinator-heartbeat').exists())
        for _ in range(3):
            contender = self.kick(runtime_b)
            self.assertEqual(contender.wait(timeout=30), 0)
        self.assertIsNone(launcher.poll())
        self.assertEqual(self.database.get(B).attempts, 0)
        durable_write(self.root / 'elapsed', b'601')
        self.wait_for(lambda: self.json_file('coordinator.json').get('runtime') == str(runtime_b),
                      'new runtime replaced hung import after missing-heartbeat grace')
        self.state(A, 'NOT_STARTED')
        self.finish(B)

    def test_hung_idle_coordinator_is_replaced_only_after_new_runtime(self) -> None:
        runtime_a = self.monitored_runtime(A, FREEZE)
        self.accept(A)
        durable_write(self.root / 'freeze', b'ready')
        durable_write(self.root / 'ignore-term', b'ready')
        self.spawn(runtime_a)
        self.wait_for(lambda: (self.root / 'blocked').exists(), 'idle coordinator froze')
        pid = self.json_file('coordinator.json')['pid']
        heartbeat = self.root / 'coordinator-heartbeat'
        self.assertTrue(heartbeat.exists())
        os.utime(heartbeat, (1, 1))
        self.checked(runtime_a, pid)
        self.assertEqual(self.json_file('coordinator.json')['pid'], pid)
        runtime_b = self.runtime(B)
        self.accept(B)
        self.wait_for(lambda: self.json_file('coordinator.json').get('runtime') == str(runtime_b),
                      'new runtime replaced stale idle coordinator')
        self.assertNotEqual(self.json_file('coordinator.json')['pid'], pid)
        self.assertEqual(self.json_file('coordinator-exit.json')['signal'], signal.SIGKILL)
        self.finish(A)
        self.finish(B)
        self.assertEqual([self.database.get(key).attempts for key in (A, B)], [1, 1])

    def test_hung_coordinator_with_each_inflight_state_is_preserved(self) -> None:
        runtime_a = self.monitored_runtime(A, FREEZE)
        self.accept(A)
        self.spawn(runtime_a)
        self.state(A, 'PREPARING')
        durable_write(self.root / 'freeze', b'ready')
        self.wait_for(lambda: (self.root / 'blocked').exists(), 'busy coordinator froze')
        pid = self.json_file('coordinator.json')['pid']
        heartbeat = self.root / 'coordinator-heartbeat'
        self.assertTrue(heartbeat.exists())
        os.utime(heartbeat, (1, 1))
        runtime_b = self.runtime(B)
        self.accept(B)
        for state, gates in (('PREPARING', ()), ('STARTING', ('start',)), ('RUNNING', ('run',))):
            self.release(A, *gates)
            self.state(A, state)
            (self.root / 'checks').unlink(missing_ok=True)
            self.checked(runtime_b, pid)
            self.assertEqual(self.json_file('coordinator.json')['pid'], pid)
            self.assertEqual(self.database.get(B).attempts, 0)
        durable_write(self.root / 'unfreeze', b'ready')
        self.finish(A)
        self.finish(B)

    def test_slow_heartbeating_coordinator_survives_new_runtime_and_long_uptime(self) -> None:
        runtime_a = self.monitored_runtime(A, SLOW)
        self.accept(A)
        durable_write(self.root / 'slow', b'ready')
        self.spawn(runtime_a)
        self.wait_for(lambda: (self.root / 'blocked').exists(), 'slow coordinator started')
        pid = self.json_file('coordinator.json')['pid']
        heartbeat = self.root / 'coordinator-heartbeat'
        self.assertTrue(heartbeat.exists())
        original = heartbeat.stat().st_mtime
        runtime_b = self.runtime(B)
        self.accept(B)
        durable_write(self.root / 'elapsed', b'1200')
        self.checked(runtime_b, pid)
        self.wait_for(lambda: heartbeat.stat().st_mtime > original, 'heartbeat progressed while idle')
        (self.root / 'checks').unlink(missing_ok=True)
        self.checked(runtime_b, pid)
        self.assertEqual(self.json_file('coordinator.json')['pid'], pid)
        self.assertEqual(self.database.get(B).attempts, 0)
        durable_write(self.root / 'unfreeze', b'ready')
        self.finish(A)
        self.finish(B)
