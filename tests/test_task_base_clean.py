# Generated clean/GC integration for retained delta-base byte accounting and repository scope.
# Reuses the hermetic Linux-tool fixture; no remote connection or command execution occurs.
import time
from pathlib import Path

from clean_support import CleanFixture
from rbox.delivery import bases
from rbox.tasks.files import digest


class BaseCleanTests(CleanFixture):
    def retain(self, repo: str) -> Path:
        package = self.base / f'payload-{repo}'
        package.write_bytes(b'fixture' * 1024)
        expected = digest(package)
        bases.retain_base(self.root / 'inbox', package, repo, expected)
        path = self.root / 'inbox/bases' / repo / expected
        self.age(path, int(time.time()) - 9 * 86400)
        return path

    def test_cleanup_selects_old_bases_and_accounts_dry_run_bytes(self) -> None:
        path = self.retain('demo')
        result = self.execute(dry_run=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(path.exists())
        self.assertIn('delta bases:', result.stdout)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(path.exists())
        self.assertIn('delta bases:', result.stdout)

    def test_repo_cleanup_preserves_other_repository_bases(self) -> None:
        selected = self.retain('demo')
        kept = self.retain('other')
        result = self.execute(repo='demo')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(selected.exists())
        self.assertTrue(kept.exists())

    def test_recent_bases_survive_safe_cleanup(self) -> None:
        path = self.retain('demo')
        self.age(path, int(time.time()))
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(path.exists())
