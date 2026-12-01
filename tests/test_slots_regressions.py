# Regression coverage for matching-stamp probes and waiter-to-holder handoff.
# Runs generated scripts with real flock leases in private homes through the runner seam.
import fcntl
import contextlib
import io
import os
from unittest.mock import patch

from clean_support import CleanFixture
from rbox import config, ensure, scheduling, transfer
from rbox.remote import Remote
from rbox.slots.scripts import ensure_probe
from shell_support import run_script


class SlotRegressions(CleanFixture):
    def test_sync_rejects_stamp_changed_between_generation_and_acquisition(self) -> None:
        before = config.parse_box({'name': 'box-a', 'slots': 2})
        after = config.parse_box({'name': 'box-a', 'slots': 2, 'repo_slots': 2})
        stamp = self.root / 'stamp'
        expected = ensure.stamp(before)
        stamp.write_text(expected)
        (self.root / 'slots').write_text('2\n')
        (self.bin / 'mkdir').symlink_to('/bin/mkdir')
        directory = self.directory('work/demo/tree')
        original = (directory / 'data').read_bytes()
        with patch.object(scheduling, 'admission', return_value=f'echo touched > "{directory}/data"'):
            source = transfer.checkout(str(directory), 'a' * 40, 1, box=before, repo='demo',
                                       expected=expected)
        (self.root / 'repo_slots').write_text('2\n')
        stamp.write_text(ensure.stamp(after))
        result = run_script(source, env=self.env, timeout=5)
        self.assertEqual((directory / 'data').read_bytes(), original)
        self.assertEqual(result.code, 1, result.stderr)
        self.assertIn(f'expected stamp {expected[:12]}'.encode(), result.stderr)
        self.assertEqual(list((self.root / 'queue').glob('*')), [])
        for path in [self.root, self.root / 'lock', *(self.root / 'locks').iterdir()]:
            descriptor = os.open(path, os.O_RDONLY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(descriptor)

    def test_matching_stamp_probe_returns_while_box_lock_is_held(self) -> None:
        box = config.parse_box({'name': 'box-a'})
        (self.root / 'slots').write_text('1\n')
        self.tool('getent', 'printf "builder:x:1:1::%s:/bin/bash\\n" "$HOME"\n')
        (self.bin / 'cut').symlink_to('/usr/bin/cut')
        (self.bin / 'bash').symlink_to('/bin/bash')
        with patch('rbox.admin.system_path', return_value='"$PATH"'), \
                patch('rbox.clean.timer.probe', return_value=':'), \
                (self.root / 'lock').open('rb') as lock:
            expected = ensure.stamp(box)
            (self.root / 'stamp').write_text(expected + '\n')
            fcntl.flock(lock, fcntl.LOCK_EX)
            source = ensure_probe(box, expected, False)
            result = run_script(source, env=self.env, timeout=2)
            self.assertEqual(result.code, 0, result.stderr)
            with patch.dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.home / 'state')):
                remote = Remote(box)
            with patch.object(remote, 'execute', side_effect=lambda command, **_:
                              run_script(command, env=self.env, timeout=2)), \
                    patch.object(ensure, 'State', return_value=remote.state), \
                    patch.object(remote.state, 'ensured'), patch.object(ensure, 'prune_after_ensure'), \
                    patch.object(ensure, 'run_after_ensure'), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ensure.ensure(remote, lock_timeout=0.1), 0)
        self.assertEqual(result.stdout, (expected + '\n').encode())
        self.assertNotIn('register waiter', source)
        self.assertNotIn('flock -w', source)
        self.assertEqual(list((self.root / 'queue').glob('*')), [])

    def test_holder_is_written_before_waiter_removal_and_survives_it(self) -> None:
        key = 'a' * 32
        source = 'exec 9>"$HOME/.rbox/lock"\n' + scheduling.acquire(1, key, 'repo-a')
        # Observe the actual removal boundary, including the old remove action on unfixed code.
        source = source.replace('elif action == "remove":',
                                'elif action == "remove":\n'
                                '        assert read(root / "holder").get("job") == args[0]')
        source = source.replace('elif action in ("remove", "dequeue"):',
                                'elif action in ("remove", "dequeue"):\n'
                                '        assert read(root / "holder").get("job") == args[0]')
        source += f'[[ ! -e "$HOME/.rbox/queue/{key}" ]]\n'
        source += '[[ -f "$HOME/.rbox/holder" ]]\n'
        result = run_script(source, env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertNotIn(b'AssertionError', result.stderr)
