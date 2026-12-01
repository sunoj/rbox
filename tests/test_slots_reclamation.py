# Shared admission reclamation protects every held repo, including sync holders without jobs.
# Executes bundled cleanup in isolated homes with synthetic /proc identities and disk probes.
import fcntl

from clean_support import CleanFixture
from rbox import clean
from rbox.clean.reclamation import script
from rbox.scheduling import records, target_cap
from shell_support import run_script


class SlotReclamation(CleanFixture):
    def setUp(self) -> None:
        super().setUp()
        proc = self.home / 'proc/42'
        proc.mkdir(parents=True)
        (proc / 'stat').write_text('42 (fixture) ' + ' '.join(['0'] * 19 + ['live']))
        for repo in ('repo-a', 'repo-b', 'unused'):
            self.directory('target/' + repo)
            records.write(self.root, self.root / 'warm' / repo, {'expires': self.old, 'finished': self.old})
        for slot, repo in enumerate(('repo-a', 'repo-b')):
            path = self.root / 'holder' if slot == 0 else self.root / 'holders' / str(slot)
            records.write(self.root, path, {'job': 'sync-' + str(slot + 1) * 32, 'repo': repo,
                                          'slot': slot, 'pid': 42, 'identity': 'live', 'started': self.old})

    def execute_cleanup(self, shared: bool, *, late_repo: str = '', pressure: bool = False,
                        index: int = 0) -> None:
        source = script('box-a', 10 ** 12 if pressure else 0,
                        already_locked=shared, expired=not pressure, legacy=False)
        source = source.replace('/proc/{pid}/stat', str(self.home) + '/proc/{pid}/stat')
        if shared:
            source = 'exec 9>"$HOME/.rbox/lock"\nflock -s 9\n' + source
        if late_repo:
            (self.root / 'locks').mkdir(exist_ok=True)
            # Model a different job taking its repo lease only after the protected-path snapshot.
            lock = f'repo+{index}+{late_repo}.lock' if index else f'repo-{late_repo}.lock'
            source = source.replace("opener=''", f'exec 6>"$HOME/.rbox/locks/{lock}"\n'
                                    'flock -n 6\nopener=\'\'')
        result = run_script(source, env=self.env)
        self.assertEqual(result.code, 0, result.stderr)

    def test_shared_admission_never_expires_any_live_holder_target(self) -> None:
        self.execute_cleanup(True)
        self.assertTrue((self.root / 'target/repo-a/data').exists())
        self.assertTrue((self.root / 'target/repo-b/data').exists())
        self.assertFalse((self.root / 'target/unused').exists())

    def test_exclusive_reclamation_keeps_its_full_idle_scope(self) -> None:
        self.execute_cleanup(False)
        self.assertEqual(list((self.root / 'target').iterdir()), [])

    def test_repo_starting_after_snapshot_keeps_target_and_checkout(self) -> None:
        self.directory('work/unused/task', checkout=True)
        for pressure in (False, True):
            with self.subTest(pressure=pressure):
                self.execute_cleanup(True, late_repo='unused', pressure=pressure)
                self.assertTrue((self.root / 'target/unused/data').exists())
                self.assertTrue((self.root / 'work/unused/task/data').exists())

    def test_every_repo_lease_blocks_shared_reclamation_and_checkout_cleaning(self) -> None:
        (self.root / 'slots').write_text('4')
        (self.root / 'repo_slots').write_text('3')
        checkout = self.directory('work/unused/task', checkout=True)
        target = self.root / 'target/unused'
        for index in range(3):
            with self.subTest(index=index):
                self.execute_cleanup(True, late_repo='unused', pressure=True, index=index)
                self.assertTrue(checkout.is_dir())
                self.assertTrue(target.is_dir())
        self.execute_cleanup(True, pressure=True)
        self.assertFalse(checkout.exists())
        self.assertFalse(target.exists())

    def test_named_and_scoped_target_cleaning_skip_numbered_leases(self) -> None:
        (self.root / 'slots').write_text('3')
        (self.root / 'repo_slots').write_text('3')
        target = self.root / 'target/unused'
        locks = self.root / 'locks'
        locks.mkdir()
        for name in ('repo-unused.lock', 'repo+1+unused.lock', 'repo+2+unused.lock'):
            with self.subTest(name=name), (locks / name).open('w') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                for options in (dict(targets=('unused',)), dict(level='target', repo='unused')):
                    result = run_script(clean.script('box-a', legacy=False, **options), env=self.env)
                    self.assertEqual(result.code, 0, result.stderr)
                    self.assertTrue(target.is_dir())
        result = run_script(clean.script('box-a', targets=('unused',), legacy=False), env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertFalse(target.exists())

    def test_target_cap_prepare_skips_a_numbered_lease(self) -> None:
        (self.root / 'slots').write_text('3')
        (self.root / 'repo_slots').write_text('3')
        target = self.root / 'target/unused'
        locks = self.root / 'locks'
        locks.mkdir()
        source = target_cap.prepare('unused', 1, numbered=True)
        with (locks / 'repo+2+unused.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = run_script(source, env=self.env)
            self.assertEqual(result.code, 0, result.stderr)
            self.assertTrue(target.is_dir())
        result = run_script(source, env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertFalse(target.exists())
