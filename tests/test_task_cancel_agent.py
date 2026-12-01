# Generated durable Bash against real SQLite, real locks and gated admission cleanup.
# The fixture substitutes only external payload/disk work and non-Linux boot identity.
import fcntl
import os
import shlex
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from process_support import stop_home, waitfor
from rbox import scheduling, transfer, task_agent_cancel
from rbox.tasks import agent
from rbox.tasks.custody import log_writer
from rbox.tasks.model import Record
import test_task_cancel

KEY = test_task_cancel.KEY


class CancelAgentTests(unittest.TestCase):
    setUp = test_task_cancel.TaskCancelTests.setUp
    preparing = test_task_cancel.TaskCancelTests.preparing

    def request(self) -> None:
        with patch('rbox.tasks.files.boot_id', return_value='other-boot'):
            test_task_cancel.TaskCancelTests.request(self)

    def launch(self, admission: str = ':', payload: str = 'cd "$HOME"') -> subprocess.Popen[bytes]:
        self.preparing()
        (self.home / '.rbox/jobs' / KEY).mkdir(parents=True)
        (self.home / '.rbox/stamp').write_text(test_task_cancel.HASH)
        tools = self.home / 'bin'
        tools.mkdir()
        adapter = Path(__file__).parent / 'clean_support/linux_tools.py'
        (tools / 'flock').write_text(f'#!{sys.executable}\n' + adapter.read_text())
        (tools / 'flock').chmod(0o700)
        original = agent.callback

        def callback(operation: str, record: Record) -> str:
            command = original(operation, record)
            if operation != 'register':
                return command
            program = ('import sys; from rbox.tasks import agent; '
                       'agent.boot_id=lambda: "fixture-boot"; '
                       'raise SystemExit(agent.main(sys.argv[1:]))')
            return shlex.join([sys.executable, '-c', program, operation, KEY, 'attempt'])

        with patch.object(scheduling, 'maintenance', return_value=':'), \
                patch.object(scheduling, 'admission', return_value=admission), \
                patch.object(transfer, 'apply_payload', return_value=payload), \
                patch.object(agent, 'callback', side_effect=callback):
            source = agent.script(self.database.get(KEY))
        path = self.home / 'agent.sh'
        path.write_text(source)
        environment = dict(os.environ, HOME=str(self.home), PYTHONPATH=str(Path.cwd()),
                           PATH=str(tools) + os.pathsep + os.environ['PATH'])
        with log_writer(self.directory) as lease:
            process = subprocess.Popen(['/bin/bash', str(path)], stdout=lease, stderr=lease,
                                       env=environment)
        self.addCleanup(stop_home, self.home, (process,))
        return process

    def test_lock_wait_cancel_is_prompt_and_helper_releases_log_custody(self) -> None:
        (self.home / '.rbox/locks').mkdir()
        with (self.home / '.rbox/locks/repo-demo.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            process = self.launch()
            self.assertTrue(waitfor(lambda: b'waiting for lock' in
                                     (self.directory / 'log').read_bytes(), 10, .01))
            self.request()
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(timeout=2), 143, (self.directory / 'log').read_text())
        self.assertTrue(self.database.settle(KEY, 'attempt'))
        self.assertEqual(self.database.get(KEY).state, 'CANCELLED')
        self.assertEqual(list((self.home / '.rbox').glob('slot-*.tmp')), [])

    def test_term_before_wait_is_not_lost_after_the_flag_is_set(self) -> None:
        (self.home / '.rbox/locks').mkdir()
        original = task_agent_cancel.acquire

        def acquire(key: str, repo: str) -> str:
            source = original(key, repo)
            call = 'rbox_wait_lock' if '\nrbox_wait_lock ||' in source else 'wait "$rbox_waiter"'
            signal = '\ntouch "$HOME/pre-wait"\nkill -TERM $$\n'
            return source.replace('\n' + call + ' ||', signal + call + ' ||')

        with (self.home / '.rbox/locks/repo-demo.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with patch.object(task_agent_cancel, 'acquire', side_effect=acquire):
                process = self.launch()
            self.assertTrue(waitfor(lambda: (self.home / 'pre-wait').exists(), 10, .01))
            self.assertEqual(process.wait(timeout=2), 143, (self.directory / 'log').read_text())
        self.assertTrue(self.database.settle(KEY, 'attempt'))
        self.assertEqual(self.database.get(KEY).state, 'NOT_STARTED')

    def test_admission_cancel_waits_for_cleanup_then_never_launches(self) -> None:
        os.mkfifo(self.home / 'release')
        process = self.launch('touch "$HOME/admission"\ncat "$HOME/release"\ntouch "$HOME/cleaned"')
        self.assertTrue(waitfor(lambda: (self.home / 'admission').exists(), 10, .01))
        self.request()
        process.send_signal(signal.SIGTERM)
        with self.assertRaises(subprocess.TimeoutExpired):
            process.wait(timeout=.2)
        (self.home / 'release').write_text('released\n')
        process.wait(timeout=10)
        self.assertTrue((self.home / 'cleaned').exists())
        self.assertTrue(self.database.settle(KEY, 'attempt'))
        self.assertEqual(self.database.get(KEY).state, 'CANCELLED')
        self.assertEqual(self.database.get(KEY).attempts, 1)

    def test_payload_cancel_waits_for_apply_then_never_launches(self) -> None:
        os.mkfifo(self.home / 'release')
        payload = 'touch "$HOME/applying"; cat "$HOME/release"; touch "$HOME/applied"; cd "$HOME"'
        process = self.launch(payload=payload)
        self.assertTrue(waitfor(lambda: (self.home / 'applying').exists(), 10, .01))
        self.request()
        process.send_signal(signal.SIGTERM)
        with self.assertRaises(subprocess.TimeoutExpired):
            process.wait(timeout=.2)
        (self.home / 'release').write_text('released\n')
        process.wait(timeout=10)
        self.assertTrue((self.home / 'applied').exists())
        self.assertTrue(self.database.settle(KEY, 'attempt'))
        self.assertEqual(self.database.get(KEY).state, 'CANCELLED')
