# Portable generated-shell regressions for lock isolation and command-group cleanup.
# Uses private homes, real flock leases and callback stubs through the shell test harness.
import errno
import fcntl
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from threading import Event
from unittest.mock import patch

from clean_support import CleanFixture
from process_support import waitfor
from rbox import jobs, runner, scheduling, transfer
from rbox.tasks import agent
from rbox.tasks.model import Record, Spec
from shell_support import run_script

KEY = "a" * 32
STAMP = "b" * 64


class CommandCleanupTests(CleanFixture):
    def setUp(self) -> None:
        super().setUp()
        (self.root / "slots").write_text("3\n")
        (self.root / "stamp").write_text(STAMP)
        self.job(int(KEY, 16))
        for name in ("mv", "env", "mkdir", "od", "cut"):
            executable = shutil.which(name)
            assert executable is not None
            (self.bin / name).symlink_to(executable)
        self.spec = Spec(KEY, "box-a", "builder", "demo", "c" * 40, (), (), 1, STAMP, 0, 1024 ** 3)

    def script(self, mode: str, command: list[str]) -> str:
        if mode == "legacy":
            return ('set -eu\nexec 9>"$HOME/.rbox/lock"\n' + scheduling.acquire(1, KEY, "demo")
                    + jobs.worker(KEY, "~", command, repo="demo"))
        from dataclasses import replace
        record = Record(replace(self.spec, command=tuple(command)), "d" * 64, "PREPARING", token="test")
        with patch.object(agent, "callback", side_effect=lambda operation, _: "task_callback " + operation), \
                patch.object(scheduling, "maintenance", return_value=":"), \
                patch.object(scheduling, "admission", return_value=":"), \
                patch.object(transfer, "apply_payload", return_value=":"):
            source = agent.script(record)
        return ('task_callback() { if [ "$1" = finish ]; then '
                'printf "%s\\n" "$2" > "$job/exit"; fi; }\n' + source)

    def command(self, source: str) -> list[str]:
        path = self.home / "command.py"
        path.write_text(source)
        return [sys.executable, str(path)]

    def assert_leases_free(self) -> None:
        paths = [self.root, self.root / "lock", *(self.root / "locks").glob("*.lock")]
        for path in paths:
            descriptor = os.open(path, os.O_RDONLY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(descriptor)

    def test_user_command_and_descendant_see_no_lease_descriptors(self) -> None:
        probe = ('import os\nfrom pathlib import Path\n'
                 'root = Path.home() / ".rbox"\n'
                 'paths = [root, root / "lock", *root.joinpath("locks").glob("*.lock")]\n'
                 'leases = {(p.stat().st_dev, p.stat().st_ino): str(p) for p in paths}\n'
                 'for fd in range(256):\n'
                 '    try: value = os.fstat(fd)\n'
                 '    except OSError: continue\n'
                 '    if (value.st_dev, value.st_ino) in leases:\n'
                 '        print(leases[value.st_dev, value.st_ino])\n')
        descendant = self.home / "probe.py"
        descendant.write_text(probe)
        command = self.command(probe + 'import subprocess, sys\n'
                               f'subprocess.run([sys.executable, {str(descendant)!r}], check=True)\n')
        for mode in ("legacy", "task"):
            with self.subTest(mode=mode):
                result = run_script(self.script(mode, command), env=self.env)
                self.assertEqual(result.code, 0, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assert_leases_free()

    def test_only_acquired_slot_descriptor_remains_open_in_owner(self) -> None:
        probe = self.command('import os\n'
                             'for fd in (10, 11, 12):\n'
                             '    try: os.fstat(fd)\n'
                             '    except OSError: continue\n'
                             '    print(fd)\n')
        import shlex
        source = 'exec 9>"$HOME/.rbox/lock"\n' + scheduling.acquire(1, KEY, "demo")
        result = run_script(source + shlex.join(probe), env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(result.stdout, b"10\n")

    def background(self, *, wait: bool) -> list[str]:
        child = self.home / "sleep.py"
        child.write_text('import os, signal\nfrom pathlib import Path\nfrom threading import Event\n'
                         'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                         'Path.home().joinpath("child-pid").write_text(str(os.getpid()))\n'
                         'Event().wait(600)\n')
        return self.command('import subprocess, sys\nfrom pathlib import Path\n'
                            'from threading import Event\n'
                            f'child = subprocess.Popen([sys.executable, {str(child)!r}])\n'
                            'while not Path.home().joinpath("child-pid").exists(): Event().wait(.01)\n'
                            + ('child.wait()\n' if wait else 'raise SystemExit(23)\n'))

    def child_stopped(self) -> bool:
        pid = int((self.home / "child-pid").read_text())
        if sys.platform == "linux":
            try:
                return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
            except FileNotFoundError:
                return True
        try:
            os.kill(pid, 0)
            return False
        except ProcessLookupError:
            return True

    def stop_child(self) -> None:
        marker = self.home / "child-pid"
        if marker.exists() and not self.child_stopped():
            os.kill(int(marker.read_text()), signal.SIGKILL)

    def release(self, process: subprocess.Popen[bytes]) -> None:
        """Wake the worker held on the release FIFO; kill it if it never reached the FIFO."""
        deadline = time.monotonic() + 30
        while process.poll() is None and time.monotonic() < deadline:
            try:
                descriptor = os.open(self.home / "release", os.O_WRONLY | os.O_NONBLOCK)
            except OSError as error:  # ENXIO: no reader yet; never block on an absent one
                if error.errno != errno.ENXIO:
                    raise
                Event().wait(0.05)
                continue
            with os.fdopen(descriptor, "w") as release:
                release.write("finish\n")
            return
        if process.poll() is None:
            process.kill()

    def test_background_term_survivor_is_killed_and_leases_free_at_terminal_state(self) -> None:
        self.addCleanup(self.stop_child)
        for mode in ("legacy", "task"):
            with self.subTest(mode=mode):
                (self.home / "child-pid").unlink(missing_ok=True)
                terminal = self.root / "jobs" / KEY / "exit"
                terminal.unlink(missing_ok=True)
                command = self.background(wait=False)
                source = self.script(mode, command)
                # Hold the owning shell alive after publication to check release at the boundary.
                source = source.replace('    exit "$code"', '    read -r _ < "$HOME/release"\n'
                                        '    exit "$code"')
                os.mkfifo(self.home / "release")
                path = self.home / "worker.sh"
                path.write_text(source)
                process = runner.spawn(["/bin/bash", str(path)], output=self.home / "output", env=self.env)
                try:
                    self.assertTrue(waitfor(terminal.exists, 60))
                    self.assertEqual(terminal.read_text(), "23\n")
                    self.assertTrue(waitfor(self.child_stopped, 30))
                    self.assert_leases_free()
                finally:
                    self.release(process)
                    self.assertEqual(process.wait(timeout=60), 23)
                    (self.home / "release").unlink()

    def test_owner_term_interrupts_wait_and_cleans_command_group_before_exit(self) -> None:
        self.addCleanup(self.stop_child)
        for mode in ("legacy", "task"):
            with self.subTest(mode=mode):
                (self.home / "child-pid").unlink(missing_ok=True)
                path = self.home / "worker.sh"
                path.write_text(self.script(mode, self.background(wait=True)))
                process = runner.spawn(["/bin/bash", str(path)], output=self.home / "output", env=self.env)
                try:
                    self.assertTrue(waitfor(lambda: (self.home / "child-pid").exists(), 60))
                    process.terminate()
                    self.assertEqual(process.wait(timeout=60), 143)
                    self.assertEqual((self.root / "jobs" / KEY / "exit").read_text(), "143\n")
                    self.assertTrue(waitfor(self.child_stopped, 30))
                    self.assert_leases_free()
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=60)

    def test_execution_timeout_cleans_command_group_and_releases_leases(self) -> None:
        self.addCleanup(self.stop_child)
        for mode in ("legacy", "task"):
            with self.subTest(mode=mode):
                (self.home / "child-pid").unlink(missing_ok=True)
                command = self.background(wait=True)
                with self.assertRaises(runner.CommandTimeout):
                    run_script(self.script(mode, command), env=self.env, timeout=2)
                self.assertTrue((self.home / "child-pid").exists())
                self.assertTrue(waitfor(self.child_stopped, 30))
                self.assertEqual((self.root / "jobs" / KEY / "exit").read_text(), "143\n")
                self.assert_leases_free()
