# Generated lock hierarchy exercised by concurrent shell acquirers in private homes.
# Verifies slot capacity, repo serialization, maintenance admission and deadlock avoidance.
import shutil
import time
from threading import Event
from typing import Callable
from unittest.mock import patch

from clean_support import CleanFixture
from rbox import config, jobs, runner, scheduling, toolchain, transfer
from rbox.remote import Remote
from shell_support import run_script


def portable(script: str) -> str:
    # Supply a portable process identity for this mocked shell harness on macOS.
    return script.replace('return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]',
                          'os.kill(pid, 0); return str(pid)')


class SlotLocks(CleanFixture):
    def setUp(self) -> None:
        super().setUp()
        self.children = []
        self.addCleanup(self.stop)
        (self.root / 'slots').write_text('2')

    def stop(self) -> None:
        for index in range(1, 5):
            self.release(index)
        for child in self.children:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=10)

    def wait_for(self, predicate: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 10
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail('Timed out waiting for fixture barrier')
            Event().wait(0.02)

    def start(self, index: int, repo: str, *, exclusive: bool = False, repo_slots: int = 1,
              durable: bool = True) -> None:
        locks = (scheduling.exclusive(5, 'ensure') if exclusive
                 else scheduling.acquire(5, f'{index:032x}', repo, repo_slots=repo_slots, durable=durable))
        script = 'set -eu\nexec 9>"$HOME/.rbox/lock"\n' + locks
        script += f'python3 -c "from pathlib import Path; Path(\'$HOME/ready-{index}\').touch()"\n'
        script += (f'python3 -c "from pathlib import Path; from threading import Event; '
                   f'p=Path(\'$HOME/release-{index}\'); '
                   'exec(\'while not p.exists(): Event().wait(.02)\')"\n')
        script = portable(script)
        path = self.home / f'script-{index}'
        path.write_text(script)
        self.children.append(runner.spawn(['/bin/bash', str(path)], output=self.home / f'log-{index}',
                                          env=self.env))

    def ready(self, index: int) -> bool:
        return (self.home / f'ready-{index}').exists()

    def release(self, index: int) -> None:
        (self.home / f'release-{index}').touch()

    def test_two_repos_overlap_same_repo_waits_and_no_lock_cycle(self) -> None:
        self.start(1, 'repo-a')
        self.wait_for(lambda: self.ready(1))
        self.start(2, 'repo-a')
        self.start(3, 'repo-b')
        self.wait_for(lambda: self.ready(3))
        self.assertFalse(self.ready(2))
        # If the repo-a waiter took the free slot before its repo lock, repo-b would deadlock here.
        self.release(1)
        self.wait_for(lambda: self.ready(2))
        self.release(2)
        self.release(3)
        for child in self.children:
            self.assertEqual(child.wait(timeout=10), 0)

    def test_three_same_repo_jobs_hold_distinct_slots_and_a_fourth_waits(self) -> None:
        (self.root / 'slots').write_text('4')
        (self.root / 'repo_slots').write_text('3')
        for index in range(1, 4):
            self.start(index, 'repo-a', repo_slots=3)
            self.wait_for(lambda: self.ready(index))
        self.start(4, 'repo-a', repo_slots=3)
        output = self.home / 'log-4'
        self.wait_for(lambda: output.read_text().count('repo repo-a; slot') == 3)
        self.assertFalse(self.ready(4))
        for slot in range(3):
            self.assertIn(f'repo repo-a; slot {slot}', output.read_text())
        self.release(2)
        self.wait_for(lambda: self.ready(4))
        self.assertEqual(sorted(path.name for path in (self.root / 'locks').glob('repo[+-]*')),
                         ['repo+1+repo-a.lock', 'repo+2+repo-a.lock', 'repo-repo-a.lock'])

    def test_dotted_repository_does_not_collide_with_numbered_lease(self) -> None:
        (self.root / 'slots').write_text('3')
        (self.root / 'repo_slots').write_text('2')
        for index, repo in enumerate(('demo', 'demo', 'demo.1'), 1):
            self.start(index, repo, repo_slots=2, durable=repo == 'demo')
            self.wait_for(lambda: self.ready(index))
        locks = self.root / 'locks'
        self.assertTrue((locks / 'repo+1+demo.lock').is_file())
        self.assertTrue((locks / 'repo-demo.1.lock').is_file())

    def test_shared_checkout_waiter_releases_partial_leases_and_then_holds_all(self) -> None:
        (self.root / 'slots').write_text('3')
        (self.root / 'repo_slots').write_text('2')
        for index in (1, 2):
            self.start(index, 'demo', repo_slots=2)
            self.wait_for(lambda: self.ready(index))
        self.release(1)
        self.assertEqual(self.children[0].wait(timeout=10), 0)
        self.start(3, 'demo', repo_slots=2, durable=False)
        self.wait_for(lambda: 'waiting for lock' in (self.home / 'log-3').read_text())
        self.start(4, 'demo', repo_slots=2)
        self.wait_for(lambda: self.ready(4))
        self.assertFalse(self.ready(3))
        for index in (2, 4):
            self.release(index)
            self.assertEqual(self.children[index - 1].wait(timeout=10), 0)
        self.wait_for(lambda: self.ready(3))
        script = 'exec 9>"$HOME/.rbox/lock"\n'
        script += scheduling.acquire(0.1, 'e' * 32, 'demo', repo_slots=2, durable=True)
        self.assertEqual(run_script(portable(script), env=self.env).code, 75)

    def test_sync_waits_for_detached_run_worker_with_free_box_slots(self) -> None:
        (self.root / 'slots').write_text('3')
        (self.root / 'repo_slots').write_text('2')
        for name in ('env', 'mkdir', 'mv', 'nohup'):
            executable = shutil.which(name)
            assert executable is not None
            (self.bin / name).symlink_to(executable)
        box = config.parse_box({'name': 'box-a', 'slots': 3, 'repo_slots': 2})
        job = 'a' * 32
        directory = self.directory('work/demo/legacy')
        self.addCleanup(self.release, 1)
        command = '''from pathlib import Path
from threading import Event
from os import fstat
for fd in (7, 8, 9, 10, 13):
    try:
        fstat(fd)
    except OSError:
        continue
    raise RuntimeError(f'Inherited lease descriptor {fd}')
Path.home().joinpath('ready-1').touch()
while not Path.home().joinpath('release-1').exists():
    Event().wait(0.02)
'''
        with (patch.object(scheduling, 'maintenance', return_value=''),
              patch.object(scheduling, 'admission', return_value=''),
              patch.object(jobs, 'guard_script', return_value=''),
              patch.object(toolchain, 'job_path', return_value=str(self.bin))):
            worker = jobs.worker(job, str(directory), ['python3', '-c', command], repo='demo', repo_slots=2)
            launch = jobs.launch_script(Remote(box), job, 'demo', 'stamp', worker, str(directory), 1, 5)
            checkout = transfer.checkout(str(directory), 'b' * 40, 0.1, box=box, repo='demo')
        result = run_script(portable(launch), env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        finished = self.root / 'jobs' / job / 'exit'
        try:
            self.wait_for(lambda: self.ready(1) or finished.is_file())
            self.assertTrue(self.ready(1), finished.with_name('log').read_text())
            result = run_script(portable(checkout), env=self.env)
            self.assertEqual(result.code, 75, result.stderr)
            self.assertTrue((directory / 'data').is_file())
        finally:
            self.release(1)
            self.wait_for(finished.is_file)
        self.assertEqual(finished.read_text().strip(), '0')

    def test_multi_mode_defaults_to_one_when_installed_repo_capacity_is_absent(self) -> None:
        self.start(1, 'repo-a', repo_slots=3)
        self.wait_for(lambda: self.ready(1))
        self.start(2, 'repo-a', repo_slots=3)
        self.wait_for(lambda: 'waiting for lock' in (self.home / 'log-2').read_text())
        self.assertFalse(self.ready(2))
        self.release(1)
        self.wait_for(lambda: self.ready(2))
        self.assertEqual([path.name for path in (self.root / 'locks').glob('repo-*')],
                         ['repo-repo-a.lock'])

    def test_maintenance_drains_multi_repo_waiter_that_holds_a_repo_lease(self) -> None:
        (self.root / 'repo_slots').write_text('2')
        self.start(1, 'repo-a', repo_slots=2)
        self.start(2, 'repo-a', repo_slots=2)
        self.wait_for(lambda: self.ready(1) and self.ready(2))
        self.start(3, 'repo-b', repo_slots=2)
        self.wait_for(lambda: 'waiting for lock' in (self.home / 'log-3').read_text())
        self.start(4, '-', exclusive=True)
        self.wait_for(lambda: bool(list((self.root / 'queue').glob('ensure-*'))))
        self.release(1)
        self.release(2)
        self.wait_for(lambda: self.ready(4) or self.ready(3))
        self.assertFalse(self.ready(3))
        self.release(4)
        self.wait_for(lambda: self.ready(3))

    def test_default_one_slot_serializes_different_repos(self) -> None:
        (self.root / 'slots').unlink()
        self.start(1, 'repo-a')
        self.wait_for(lambda: self.ready(1))
        self.start(2, 'repo-b')
        self.wait_for(lambda: 'waiting for lock' in (self.home / 'log-2').read_text())
        self.assertFalse(self.ready(2))
        self.release(1)
        self.wait_for(lambda: self.ready(2))
        self.release(2)

    def test_ensure_drains_both_slots_and_blocks_new_admissions(self) -> None:
        self.start(1, 'repo-a')
        self.start(2, 'repo-b')
        self.wait_for(lambda: self.ready(1) and self.ready(2))
        self.start(3, '-', exclusive=True)
        self.wait_for(lambda: bool(list((self.root / 'queue').glob('ensure-*'))))
        self.start(4, 'repo-c')
        self.release(1)
        self.assertFalse(self.ready(3))
        self.release(2)
        self.wait_for(lambda: self.ready(3))
        self.assertFalse(self.ready(4))
        self.release(3)
        self.wait_for(lambda: self.ready(4))
        self.release(4)

    def test_lock_notice_is_emitted_before_wait_and_timeout_is_bounded(self) -> None:
        self.start(1, 'repo-a')
        self.wait_for(lambda: self.ready(1))
        self.start(2, 'repo-a')
        self.wait_for(lambda: 'waiting for lock' in (self.home / 'log-2').read_text())
        self.assertIsNone(self.children[1].poll())
        self.assertIn('timeout 5 s', (self.home / 'log-2').read_text())
        script = 'exec 9>"$HOME/.rbox/lock"\n' + scheduling.acquire(0.1, 'e' * 32, 'repo-a')
        result = run_script(script, env=self.env)
        self.assertEqual(result.code, 75)
        self.assertIn(b'Box lock not acquired within 0.1 s', result.stderr)

    def start_clean(self, timeout: float) -> None:
        from rbox import clean
        script = portable(clean.script('box-a', level='safe', lock_timeout=timeout))
        path = self.home / 'clean'
        path.write_text(script)
        self.children.append(runner.spawn(['/bin/bash', '-u', str(path)],
                                          output=self.home / 'log-clean', env=self.env))

    def test_waiting_clean_goes_ahead_of_already_queued_tasks(self) -> None:
        # Issue #48: queued tasks kept the box leases while waiting for the only slot.
        (self.root / 'slots').unlink()
        self.start(1, 'repo-a')
        self.wait_for(lambda: self.ready(1))
        self.start(2, 'repo-b')
        self.start(3, 'repo-c')
        self.wait_for(lambda: all('waiting for lock' in (self.home / f'log-{index}').read_text()
                                  for index in (2, 3) if (self.home / f'log-{index}').exists()))
        self.start_clean(20)
        clean = self.children[-1]
        self.wait_for(lambda: bool(list((self.root / 'queue').glob('clean-*'))))
        self.release(1)
        self.wait_for(lambda: clean.poll() is not None or self.ready(2) or self.ready(3))
        self.assertEqual(clean.wait(timeout=10), 0, (self.home / 'log-clean').read_text())
        self.assertFalse(self.ready(2) or self.ready(3))
        self.wait_for(lambda: self.ready(2) or self.ready(3))
        self.release(2)
        self.release(3)
        self.wait_for(lambda: self.ready(2) and self.ready(3))
        for child in self.children:
            self.assertEqual(child.wait(timeout=10), 0)

    def test_waiting_ensure_goes_ahead_of_already_queued_tasks(self) -> None:
        # A queued task held box SH while waiting for the only slot, so ensure waited behind it.
        (self.root / 'slots').unlink()
        self.start(1, 'repo-a')
        self.wait_for(lambda: self.ready(1))
        self.start(2, 'repo-b')
        self.wait_for(lambda: 'waiting for lock' in (self.home / 'log-2').read_text())
        self.start(3, '-', exclusive=True)
        self.wait_for(lambda: bool(list((self.root / 'queue').glob('ensure-*'))))
        self.release(1)
        self.wait_for(lambda: self.ready(3) or self.ready(2))
        self.assertFalse(self.ready(2))
        self.release(3)
        self.wait_for(lambda: self.ready(2))
        self.release(2)
        for child in self.children:
            self.assertEqual(child.wait(timeout=10), 0)
