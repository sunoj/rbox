# Local generated-checkout harness with real locks, tar and controllable input pipes.
# Uses the existing Linux adapters and portable process identity only in test scripts.
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

from clean_support import CleanFixture
from rbox import transfer
from shell_support import install_timeout


class SyncFixture(CleanFixture):
    def setUp(self) -> None:
        super().setUp()
        self.children: list[subprocess.Popen[bytes]] = []
        self.addCleanup(self.stop_children)
        for name in ('mkdir', 'mktemp', 'tar', 'gzip'):
            executable = shutil.which(name)
            assert executable is not None
            (self.bin / name).symlink_to(executable)
        install_timeout(self.bin, self.env['PATH'])
        self.tar_pid = self.home / 'tar-pid'
        self.real_tar = shutil.which('tar')
        self.tool('tar', f'echo $$ > "{self.tar_pid}"\nexec {self.real_tar} "$@"')

    def stop_children(self) -> None:
        if self.tar_pid.exists():
            try:
                os.kill(int(self.tar_pid.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
        for child in self.children:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)
            for stream in (child.stdin, child.stdout, child.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except BrokenPipeError:
                        pass

    def start_script(self, source: str) -> subprocess.Popen[bytes]:
        source = source.replace('return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]',
                                'os.kill(pid, 0); return str(pid)')
        path = self.home / f'script-{len(self.children)}'
        path.write_text(source)
        child = subprocess.Popen(['/bin/bash', str(path)], env=self.env, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        self.children.append(child)
        return child

    def checkout(self, idle: float = 0.6, overall: float = 8) -> subprocess.Popen[bytes]:
        with patch.object(transfer, 'apply_payload', return_value='true'):
            if hasattr(transfer, 'sync_receive'):
                original = transfer.sync_receive.script
                with patch.object(transfer.sync_receive, 'script',
                                  side_effect=lambda key, **kwargs: original(key, idle, overall)):
                    source = transfer.checkout('~/tree', 'a' * 40, repo='demo')
            else:
                source = transfer.checkout('~/tree', 'a' * 40, repo='demo')
        return self.start_script(source)

    def await_path(self, path: Path) -> None:
        deadline = time.monotonic() + 5
        while not path.exists():
            if time.monotonic() > deadline:
                self.fail(f'Fixture did not create {path.name}')
            time.sleep(0.01)

    def assert_tar_gone(self) -> None:
        self.await_path(self.tar_pid)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(self.tar_pid.read_text()), 0)
        self.assertFalse((self.root / 'holder').exists())
        self.assertFalse(list((self.root / 'sync-progress').glob('*')))
