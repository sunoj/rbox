# Per-repository capacity configuration and default acquisition script snapshots.
# Snapshots predate repo_slots and cover both synchronous and interruptible waiters.
import hashlib
import tempfile
import unittest
from pathlib import Path

from rbox import ensure, scheduling
from rbox.config import parse_box
from rbox.slots import repo_capacity
from rbox.slots.scripts import acquire, capacity_write


class RepoSlots(unittest.TestCase):
    def test_config_defaults_and_bounds(self) -> None:
        self.assertEqual(parse_box({'name': 'box-a', 'slots': 4}).repo_slots, 1)
        self.assertEqual(parse_box({'name': 'box-a', 'slots': 3, 'repo_slots': 3}).repo_slots, 3)
        for value in (True, 0, -1, 4, '3', 2.0):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'repo_slots'):
                parse_box({'name': 'box-a', 'slots': 3, 'repo_slots': value})
        with self.assertRaisesRegex(ValueError, 'repo_slots'):
            parse_box({'name': 'box-a', 'repo_slots': 2})

    def test_capacity_changes_ensure_identity_and_writes_installed_repo_limit(self) -> None:
        default = parse_box({'name': 'box-a', 'slots': 4})
        enabled = parse_box({'name': 'box-a', 'slots': 4, 'repo_slots': 3})
        self.assertNotEqual(ensure.stamp(default), ensure.stamp(enabled))
        self.assertNotEqual(ensure.config_hash(default), ensure.config_hash(enabled))
        self.assertNotIn('repo_slots', capacity_write(default))
        script = capacity_write(enabled)
        self.assertIn("printf '%s\\n' 3 > \"$HOME/.rbox/repo_slots.tmp\"", script)
        self.assertIn('mv "$HOME/.rbox/repo_slots.tmp" "$HOME/.rbox/repo_slots"', script)

    def test_default_stamp_disables_previously_installed_repo_capacity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'slots').write_text('3')
            (root / 'repo_slots').write_text('3')
            components = root / 'stamp-components.json'
            components.write_text('{"repo_slots": "fixture"}')
            self.assertEqual(repo_capacity(root), 3)
            components.write_text('{}')
            (root / 'slots').write_text('1')
            self.assertEqual(repo_capacity(root), 1)

    def test_default_acquisition_scripts_are_byte_identical(self) -> None:
        snapshots = (
            (False, 'e1c08778376c95d787bd3240ef7ca6479dd66aeef37a864259b795c00479a942',
             'd721c0116a202170ff2fc37155facba691d9bf7c08700bf7dbe6c2152e7d11b7'),
            (True, 'a039608c532f1e6667cc1db56885ba5686ce84d445b1d893ae9ee938145809a9',
             '4695a5411a395ef893bff47d35f1cd485446efb505837ccaf79948b17f90ec24'),
        )
        for interruptible, ordered, scheduled in snapshots:
            with self.subTest(interruptible=interruptible):
                script = acquire(5, 'repo-a', interruptible=interruptible, repo_slots=1)
                self.assertEqual(hashlib.sha256(script.encode()).hexdigest(), ordered)
                script = scheduling.acquire(5, '1' * 32, 'repo-a', host='box-a',
                                            before_wait=':' if interruptible else '', repo_slots=1)
                self.assertEqual(hashlib.sha256(script.encode()).hexdigest(), scheduled)
