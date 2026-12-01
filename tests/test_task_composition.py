# Real Git freeze-to-delta regressions for changed and stable submodule coverage.
# Uses local repositories and stdlib fixtures; only the remote delivery boundary is substituted.
import io
import json
import random
import tarfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

import test_core
from rbox import runner
from rbox.delivery import delta, selection, upload
from rbox.tasks import snapshot
from rbox.tasks.files import digest


class CompositionTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def git(self, directory: Path, *arguments: str) -> None:
        runner.run(['git', '-c', 'protocol.file.allow=always', '-c', 'user.name=Fixture',
                    '-c', 'user.email=fixture@example.invalid', *arguments], cwd=directory).check()

    def repository(self) -> Path:
        source = self.root / 'library'
        source.mkdir()
        self.git(source, 'init', '-q')
        (source / 'data').write_bytes(random.Random(41).randbytes(32768))
        self.git(source, 'add', 'data')
        self.git(source, 'commit', '-qm', 'Library fixture')
        repo = self.root / 'demo'
        repo.mkdir()
        self.git(repo, 'init', '-q')
        for index in range(9):
            self.git(repo, 'submodule', 'add', '-q', str(source), f'libs/lib-{index}')
        self.git(repo, 'commit', '-qam', 'Superproject fixture')
        return repo

    def freeze(self, repo: Path) -> tuple[str, Path]:
        with patch.object(snapshot.protocol, 'freeze', return_value=None), redirect_stderr(io.StringIO()):
            key = snapshot.create(self.box, str(repo), ['true'], env=[],
                                  jobs_count=None, untracked=False)
        return key, snapshot.task_directory(key) / 'payload.tar'

    def members(self, package: Path) -> dict[str, int]:
        with tarfile.open(package) as archive:
            return {member.name: member.size for member in archive if member.isfile()}

    def select(self, key: str, base: Path, package: Path) -> str:
        record = snapshot.journal().get(key)
        base_hash = digest(base)
        before = (digest(base), digest(package))
        remote = Mock()
        remote.execute.return_value = runner.Result(0, json.dumps({'bases': [base_hash]}).encode())
        output = io.StringIO()
        with patch.object(upload, 'upload', return_value={'state': 'QUEUED'}) as send, \
                redirect_stderr(output):
            result = selection.deliver_selected(remote, record, package, [], {base_hash: base})
        self.assertEqual(result, {'state': 'QUEUED'})
        self.assertEqual(remote.execute.call_count, 1)
        send.assert_called_once()
        wire = send.call_args.args[2]
        self.assertNotEqual(wire, package)
        self.assertEqual(send.call_args.kwargs, {'wire': digest(wire)})
        reconstructed = self.root / 'reconstructed.tar'
        delta.apply_delta(base, wire, reconstructed, package.stat().st_size, record.digest)
        self.assertEqual(reconstructed.read_bytes(), package.read_bytes())
        self.assertEqual(before, (digest(base), digest(package)))
        self.assertEqual(len(output.getvalue().splitlines()), 2)
        self.assertIn(f'base payload {base.stat().st_size} bytes', output.getvalue())
        self.assertIn(f'payload {package.stat().st_size}', output.getvalue())
        return output.getvalue()

    def test_freeze_before_after_initialization_names_nine_absent_snapshots_and_exact_bytes(self) -> None:
        repo = self.repository()
        self.git(repo, 'submodule', 'deinit', '-f', '--all')
        _, base = self.freeze(repo)
        self.git(repo, 'submodule', 'update', '--init', '--recursive')
        key, package = self.freeze(repo)
        members = self.members(package)
        absent = {name: size for name, size in members.items() if name not in self.members(base)}
        self.assertEqual(len([name for name in absent if name.endswith('/checkout.bundle')]), 9)
        self.assertEqual(self.members(base)['input/submodules'], 0)
        self.assertGreater(members['input/submodules'], 0)
        output = self.select(key, base, package)
        self.assertIn(f'absent frozen members: {len(absent)}, {sum(absent.values())} bytes', output)
        for name, size in absent.items():
            self.assertIn(f'{name!r}={size}', output)

    def test_initialized_control_reports_zero_absent_members_and_reconstructs_exactly(self) -> None:
        repo = self.repository()
        _, base = self.freeze(repo)
        (repo / 'change').write_text('Small source change\n')
        self.git(repo, 'add', 'change')
        self.git(repo, 'commit', '-qm', 'Small change')
        key, package = self.freeze(repo)
        bundles = [name for name in self.members(base)
                   if name.startswith('input/sub/') and name.endswith('/checkout.bundle')]
        self.assertEqual(len(bundles), 9)
        output = self.select(key, base, package)
        self.assertIn('absent frozen members: 0, 0 bytes; none', output)
