# Regressions for hand-edited reclamation scripts and symlinked lifetime locks.
# Hermetic Bash nounset workers use real locks and file gates in temporary homes.
import subprocess
from collections.abc import Callable
from unittest.mock import patch

from clean_support import CleanFixture
from gc_shell_support import alive, mock_gc, waitfor
from rbox import admin, config
from rbox.clean import timer
import test_gc_loop_shell as loop_shell


class GcHandModifiedTests(CleanFixture):
    run_shell = loop_shell.GcLoopShellTests.run_shell

    def setUp(self) -> None:
        super().setUp()
        mock_gc(self)
        self.box = config.parse_box({"name": "box-a", "tools": {}})
        setting = patch.object(admin, "SYSTEM_PATH", str(self.bin))
        setting.start()
        self.addCleanup(setting.stop)

    def rejected_replacement(self, transform: Callable[[str], str]) -> None:
        routine = 'printf pass >> "$HOME/passes"'
        with patch.object(timer, "script", return_value=routine):
            source = timer.worker(self.box)
        gate = '''if [[ ! -e "$HOME/ready" ]]; then
    printf ready > "$HOME/ready"
    while [[ ! -e "$HOME/release" ]]; do /bin/sleep 0.05 6>&-; done
else
    printf resumed > "$HOME/resumed"
    while [[ ! -e "$HOME/finish" ]]; do /bin/sleep 0.05 6>&-; done
fi'''
        path = self.root / "gc-loop.sh"
        source = source.replace('sleep 0.05 6>&-', gate)
        path.write_text(source)
        log = self.root / "gc.log"
        with log.open("w") as output:
            process = subprocess.Popen(["/bin/bash", "-eu", str(path)], env=self.env,
                                       stdout=output, stderr=output)
        try:
            waitfor(lambda: (self.home / "ready").exists(), timeout=30)
            replacement = self.root / "replacement"
            replacement.write_text(transform(source))
            replacement.replace(path)
            (self.home / "release").touch()
            waitfor(lambda: (self.home / "resumed").exists() or process.poll() is not None,
                    timeout=30)
            self.assertIsNone(process.poll(), log.read_text())
            self.assertTrue(alive(self))
            self.assertEqual((self.home / "passes").read_text(), "passpass")
            self.assertEqual(log.read_text().splitlines(), [
                "Cannot reload rbox gc-loop.sh: invalid syntax or GC_VERSION assignment"])
        finally:
            (self.home / "stop").touch()
            (self.home / "release").touch()
            (self.home / "finish").touch()
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=30)

    def test_malformed_replacement_keeps_current_loop_and_lock(self) -> None:
        def malformed(source: str) -> str:
            lines = source.splitlines(keepends=True)
            lines[3] = "GC_VERSION=" + "a" * 64 + "\n"
            return "".join(lines).replace("set -eu\n", "if ; then\n", 1)

        self.rejected_replacement(malformed)

    def test_heredoc_version_cannot_drive_repeated_exec(self) -> None:
        def heredoc(source: str) -> str:
            return source.replace("GC_VERSION=", ": <<'IGNORED'\nGC_VERSION=" + "a" * 64 +
                                  "\nIGNORED\nGC_VERSION=", 1)

        self.rejected_replacement(heredoc)

    def test_lifecycle_and_worker_refuse_symlink_without_creating_target(self) -> None:
        lock = self.root / "gc.run"
        target = self.home / "sentinel"
        self.addCleanup(lambda: lock.unlink(missing_ok=True))
        for existing in (False, True):
            if existing:
                target.write_text("unchanged")
            lock.symlink_to(target)
            with patch.object(timer, "script", return_value=":"):
                worker = timer.worker(self.box).replace('sleep 0.05 6>&-', 'exit 73')
            for source in (timer.probe(self.box), worker):
                with self.subTest(existing=existing, lifecycle=source.startswith('/')):
                    try:
                        result = self.run_shell(source)
                        self.assertNotEqual(result.code, 0, result.stderr)
                        self.assertIn(b"Refusing symlink rbox gc.run lock", result.stderr)
                        self.assertEqual(target.exists(), existing)
                        if existing:
                            self.assertEqual(target.read_text(), "unchanged")
                    finally:
                        if (self.home / "launches").exists():
                            (self.home / "stop").touch()
                            waitfor(lambda: not alive(self), timeout=30)
                            (self.home / "stop").unlink()
                        if not existing:
                            target.unlink(missing_ok=True)
            lock.unlink()
