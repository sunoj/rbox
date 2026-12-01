# Regressions for startup contention, lifecycle lock errors and pre-start replacement.
# Hermetic Bash nounset workers use real kernel locks and temporary box-a homes.
import contextlib
import fcntl
import io
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from clean_support import CleanFixture
from gc_shell_support import alive, mock_gc, waitfor
from rbox import admin, config, ensure
from rbox.clean import timer
from rbox.remote import Remote
import test_gc_loop_shell as loop_shell


class GcLifecycleErrorTests(CleanFixture):
    run_shell = loop_shell.GcLoopShellTests.run_shell
    live_loop = loop_shell.GcLoopShellTests.live_loop

    def setUp(self) -> None:
        super().setUp()
        mock_gc(self)
        self.box = config.parse_box({"name": "box-a", "tools": {}})
        self.addCleanup(patch.stopall)
        patch.object(admin, "SYSTEM_PATH", str(self.bin)).start()
        patch.dict(os.environ, {"HOME": str(self.home), "RBOX_CONFIG": "",
                                "XDG_CONFIG_HOME": str(self.home / "config"),
                                "XDG_STATE_HOME": str(self.home / "state")}).start()

    def test_directory_lock_fails_matching_stamp_ensure(self) -> None:
        lock = self.root / "gc.run"
        lock.mkdir()
        self.addCleanup(lock.rmdir)
        (self.root / "stamp").write_text(ensure.stamp(self.box) + "\n")
        remote = Remote(self.box)
        with patch.object(remote, "execute", side_effect=lambda command, **_: self.run_shell(command)):
            with self.assertRaisesRegex(RuntimeError, "Cannot open rbox gc.run lock"):
                ensure.ensure(remote)
        self.assertFalse((self.home / "launches").exists())
        self.assertNotIn("ensure_stamp", remote.state.data)

    def test_worker_directory_lock_is_an_error(self) -> None:
        lock = self.root / "gc.run"
        lock.mkdir()
        self.addCleanup(lock.rmdir)
        result = self.run_shell(timer.worker(self.box))
        self.assertNotEqual(result.code, 0)
        self.assertIn(b"Cannot open rbox gc.run lock", result.stderr)

    def test_worker_waits_out_probe_lock_during_startup(self) -> None:
        adapter = Path(__file__).with_name("clean_support") / "linux_tools.py"
        source = adapter.read_text().replace(
            "            if time.monotonic() >= deadline:",
            '            expired = time.monotonic() >= deadline\n'
            '            Path(os.environ["HOME"], "contended").touch()\n'
            '            if expired:', 1)
        flock = self.bin / "flock"
        flock.unlink()
        flock.write_text(f"#!{sys.executable}\n" + source)
        flock.chmod(0o755)
        path = self.root / "gc-loop.sh"
        with patch.object(timer, "script", return_value='printf ready > "$HOME/ran"'):
            path.write_text(timer.worker(self.box).replace('sleep 0.05 6>&-', 'exit 73'))
        with (self.root / "gc.run").open("a") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX)
            process = subprocess.Popen(["/bin/bash", "-eu", str(path)], env=self.env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                # The marker follows a real failed kernel acquisition and its timeout decision.
                waitfor(lambda: (self.home / "contended").exists(), timeout=10)
                self.assertFalse((self.home / "ran").exists())
            finally:
                fcntl.flock(probe, fcntl.LOCK_UN)
                process.wait(timeout=15)
        self.assertEqual(process.returncode, 73)
        self.assertTrue((self.home / "ran").exists())
        self.assertFalse(alive(self))

    def test_unexpected_flock_errors_fail_probe_and_worker(self) -> None:
        self.tool("flock", '[[ "$*" != *"-E 75"* ]] || exit 64\n')
        for source in (timer.probe(self.box), timer.worker(self.box)):
            with self.subTest(source=source[:20]):
                result = self.run_shell(source)
                self.assertNotEqual(result.code, 0)
                self.assertIn(b"exit 64", result.stderr)
        self.assertFalse((self.home / "launches").exists())

    def test_replacement_before_start_adopts_installed_version_at_first_wake(self) -> None:
        path = self.root / "gc-loop.sh"
        old = 'printf old >> "$HOME/old"'
        new = 'printf "%s\\n" "$RBOX_TEST_WORKER" > "$HOME/updated"'
        with patch.object(timer, "script", return_value=old):
            executing = timer.worker(self.box)
        # Pause after locking, before the first pathname read, with old code already opened.
        boundary = "gc_source=" if "gc_source=" in executing else "while :; do"
        gate = ('printf ready > "$HOME/ready"\n'
                'while [[ ! -e "$HOME/release" ]]; do sleep 0.02 6>&-; done\n')
        path.write_text(executing.replace(boundary, gate + boundary, 1))
        process = subprocess.Popen(["/bin/bash", "--noprofile", "--norc", str(path)], env=self.env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            waitfor(lambda: (self.home / "ready").exists())
            with patch.object(timer, "script", return_value=new):
                result = self.run_shell(timer.probe(self.box))
            self.assertEqual(result.code, 0, result.stderr)
            self.assertFalse((self.home / "launches").exists())
            (self.home / "release").touch()
            waitfor(lambda: (self.home / "updated").exists())
            self.assertEqual((self.home / "updated").read_text().strip(), str(process.pid))
            self.assertFalse((self.home / "old").exists())
            self.assertTrue(alive(self))
        finally:
            (self.home / "release").touch()
            (self.home / "stop").touch()
            process.wait(timeout=5)

    def test_missing_file_or_version_keeps_existing_worker(self) -> None:
        routine = 'printf pass >> "$HOME/passes"'
        with patch.object(timer, "script", return_value=routine):
            self.live_loop()
        path = self.root / "gc-loop.sh"
        for installed in (None, "exit 29\n"):
            before = len((self.home / "passes").read_text())
            if installed is None:
                path.unlink()
            else:
                path.write_text(installed)
            waitfor(lambda: len((self.home / "passes").read_text()) > before)
            self.assertTrue(alive(self))

    def test_matching_stamp_wrappers_ignore_inherited_admin_path(self) -> None:
        self.env["PATH"] = "/nonexistent"
        (self.root / "stamp").write_text(loop_shell.STAMP + "\n")
        result = self.run_shell(ensure.bootstrap(self.box, loop_shell.STAMP, False).decode())
        self.assertEqual(result.code, 0, result.stderr)
        self.assertIn(b"ensure complete", result.stdout)
        (self.root / "stamp").write_text(ensure.stamp(self.box) + "\n")
        remote = Remote(self.box)
        with patch.object(remote, "execute", side_effect=lambda command, **_: self.run_shell(command)), \
                patch.object(ensure, "prune_after_ensure"), patch.object(ensure, "run_after_ensure"), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ensure.ensure(remote), 0)
        self.assertTrue(alive(self))
