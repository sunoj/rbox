# Exercise GC identity with real Bash workers, unrelated holders and overlapping probes.
# Uses hermetic box-a homes and the existing Linux/macOS process and lock test seams.
import contextlib
import io
import os
import shlex
import subprocess
from collections.abc import Iterator
from unittest.mock import patch

import test_gc_lifecycle_errors as lifecycle_errors
from gc_shell_support import alive, mock_gc, waitfor
from rbox import admin, config, ensure
from rbox.clean import timer
from rbox.remote import Remote
from clean_support import CleanFixture
from shell_support import run_script


class GcLivenessIdentityTests(CleanFixture):
    run_shell = lifecycle_errors.GcLifecycleErrorTests.run_shell
    live_loop = lifecycle_errors.GcLifecycleErrorTests.live_loop

    def setUp(self) -> None:
        super().setUp()
        mock_gc(self)
        self.box = config.parse_box({"name": "box-a", "tools": {}})
        for setting in (patch.object(admin, "SYSTEM_PATH", str(self.bin)),
                        patch.dict(os.environ, {"HOME": str(self.home), "RBOX_CONFIG": "",
                                               "XDG_CONFIG_HOME": str(self.home / "config"),
                                               "XDG_STATE_HOME": str(self.home / "state")})):
            setting.start()
            self.addCleanup(setting.stop)

    @contextlib.contextmanager
    def holder(self, arguments: list[str] | None = None, *,
               lock_command: str = "flock -x 6") -> Iterator[subprocess.Popen[bytes]]:
        path = self.home / "holder.sh"
        path.write_text('set -eu\nexec 6>>"$HOME/.rbox/gc.run"\n' + lock_command + '\n'
                        'printf ready > "$HOME/holder-ready"\n'
                        'while [[ ! -e "$HOME/release-holder" ]]; do sleep 0.05 6>&-; done\n')
        process = subprocess.Popen(arguments or ["/bin/bash", str(path)], env=self.env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            waitfor(lambda: (self.home / "holder-ready").exists())
            yield process
        finally:
            (self.home / "release-holder").touch()
            process.wait(timeout=30)
            (self.home / "holder-ready").unlink(missing_ok=True)
            (self.home / "release-holder").unlink()

    def test_unrelated_holder_fails_matching_stamp_ensure_and_is_not_killed(self) -> None:
        with self.holder() as process:
            (self.root / "stamp").write_text(ensure.stamp(self.box) + "\n")
            remote = Remote(self.box)
            with patch.object(remote, "execute", side_effect=lambda command, **_: self.run_shell(command)), \
                    patch.object(ensure, "prune_after_ensure"), patch.object(ensure, "run_after_ensure"), \
                    contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, "gc.run is held by a non-loop process") as error:
                    ensure.ensure(remote, lock_timeout=1)
            self.assertIn(str(process.pid), str(error.exception))
            self.assertIsNone(process.poll())
            self.assertFalse((self.home / "launches").exists())
            self.assertNotIn("ensure_stamp", remote.state.data)

    def test_exact_command_is_required_even_with_loop_path_and_open_lock(self) -> None:
        path = self.root / "gc-loop.sh"
        path.symlink_to(self.home / "holder.sh")
        self.addCleanup(path.unlink)
        for options in (("-eu",), ("--noprofile", "--norc")):
            args = ["/bin/bash", *options, str(path), "unexpected"]
            with self.subTest(options=options), self.holder(args) as process:
                result = self.run_shell(timer.lock_probe() + "gc_alive\n")
                self.assertNotEqual(result.code, 0)
                self.assertIn(b"gc.run is held by a non-loop process", result.stderr)
                self.assertIn(str(process.pid).encode(), result.stderr)

    def test_existing_loop_is_alive_without_pid_file(self) -> None:
        self.live_loop()
        launches = (self.home / "launches").read_text()
        remote = Remote(self.box)
        (self.root / "stamp").write_text(ensure.stamp(self.box) + "\n")
        with patch.object(remote, "execute", side_effect=lambda command, **_: self.run_shell(command)), \
                patch.object(ensure, "prune_after_ensure"), patch.object(ensure, "run_after_ensure"), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ensure.ensure(remote), 0)
        self.assertEqual((self.home / "launches").read_text(), launches)
        self.assertFalse((self.root / "gc.pid").exists())

    def test_loop_after_exec_reload_is_alive_while_new_body_is_paused(self) -> None:
        self.live_loop()
        pid = (self.home / "launches").read_text().strip()
        original_worker = timer.worker

        def paused_worker(box: timer.Box, *, stamp_bytes: bool = False) -> str:
            gate = ('if [[ "${1-}" = --locked ]]; then\n'
                    '    printf ready > "$HOME/reloaded"\n'
                    '    while [[ ! -e "$HOME/release-reload" ]]; do sleep 0.05 6>&-; done\n'
                    'fi\n')
            source = original_worker(box, stamp_bytes=stamp_bytes)
            return source.replace("while :; do\n", gate + "while :; do\n", 1)

        self.addCleanup((self.home / "release-reload").touch)
        with patch.object(timer, "script", return_value=":"), \
                patch.object(timer, "worker", side_effect=paused_worker):
            result = self.run_shell(timer.probe(self.box))
            self.assertEqual(result.code, 0, result.stderr)
            waitfor(lambda: (self.home / "reloaded").exists())
            result = self.run_shell(timer.probe(self.box))
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual((self.home / "launches").read_text().splitlines(), [pid])
        self.assertTrue(alive(self))

    def test_overlapping_probe_descriptor_does_not_hide_running_loop(self) -> None:
        self.live_loop()
        with self.holder(lock_command="flock -n -E 75 6 || [[ $? = 75 ]]") as probe:
            result = self.run_shell(timer.probe(self.box))
            self.assertIsNone(probe.poll())
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(len((self.home / "launches").read_text().splitlines()), 1)

    def test_sleeping_loop_is_alive(self) -> None:
        worker = timer.worker

        def sleeping_worker(box: timer.Box, *, stamp_bytes: bool = False) -> str:
            return worker(box, stamp_bytes=stamp_bytes).replace('sleep 0.05 6>&-',
                                       'printf ready > "$HOME/sleeping"\n    sleep 3 6>&-')

        with patch.object(timer, "worker", side_effect=sleeping_worker):
            self.live_loop()
            waitfor(lambda: (self.home / "sleeping").exists())
            result = self.run_shell(timer.lock_probe() + "gc_alive\n")
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(len((self.home / "launches").read_text().splitlines()), 1)

    def test_inherited_child_descriptor_does_not_hide_running_loop(self) -> None:
        worker = timer.worker

        def inheriting_worker(box: timer.Box, *, stamp_bytes: bool = False) -> str:
            source = worker(box, stamp_bytes=stamp_bytes).replace(' 6>&- || true', ' || true')
            return source.replace('subprocess.call(["/bin/bash", path])',
                                  'subprocess.call(["/bin/bash", path], close_fds=False)')

        routine = ('(: >&6)\nprintf ready > "$HOME/inherited"\n'
                   'while [[ ! -e "$HOME/release-child" ]]; do sleep 0.05; done')
        self.addCleanup((self.home / "release-child").touch)
        with patch.object(timer, "script", return_value=routine), \
                patch.object(timer, "worker", side_effect=inheriting_worker):
            self.live_loop()
            waitfor(lambda: (self.home / "inherited").exists())
            result = self.run_shell(timer.lock_probe() + "gc_alive\n")
        self.assertEqual(result.code, 0, result.stderr)
        self.assertTrue(alive(self))
        self.assertEqual(len((self.home / "launches").read_text().splitlines()), 1)

    def test_empty_cmdline_snapshot_during_exec_is_rechecked(self) -> None:
        self.live_loop()
        identity = timer.loop_identity().replace("gc_loop_command()", "gc_exact_loop_command()", 1)
        identity += '''gc_loop_command() {
    if [[ ! -e "$HOME/exec-snapshot" ]]; then
        printf ready > "$HOME/exec-snapshot"
        return 1
    fi
    gc_exact_loop_command
}
'''
        with patch.object(timer, "loop_identity", return_value=identity):
            result = self.run_shell(timer.probe(self.box))
        self.assertEqual(result.code, 0, result.stderr)
        self.assertTrue((self.home / "exec-snapshot").exists())
        self.assertEqual(len((self.home / "launches").read_text().splitlines()), 1)

class GcProcIdentityTests(CleanFixture):
    def test_open_lock_requires_granted_exclusive_flock(self) -> None:
        process = self.home / "proc/999999"
        (process / "fd").mkdir(parents=True)
        (process / "fdinfo").mkdir()
        lock = self.root / "gc.run"
        lock.touch()
        (process / "fd/6").symlink_to(lock)
        arguments = ["/bin/bash", "--noprofile", "--norc", str(self.root / "gc-loop.sh")]
        (process / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in arguments) + b"\0")
        source = timer.loop_identity() + "gc_proc_root=" + shlex.quote(str(process.parent)) + "\n"
        for metadata, expected in (("", 1), ("lock: 1: POSIX ADVISORY WRITE 999999\n", 1),
                                   ("lock: 1: FLOCK ADVISORY READ 999999\n", 1),
                                   ("lock: 1: FLOCK ADVISORY WRITE 999999\n", 0)):
            with self.subTest(metadata=metadata):
                (process / "fdinfo/6").write_text(metadata)
                result = run_script(source + "gc_loop_holders\n", options=("-eu",), env=self.env)
                self.assertEqual(result.code, expected, result.stderr)

    def test_proc_scan_checks_exact_nul_arguments_and_lock_inode(self) -> None:
        process = self.home / "proc" / str(os.getpid())
        (process / "fd").mkdir(parents=True)
        (process / "fdinfo").mkdir()
        (process / "fdinfo/19").write_text("lock: 1: FLOCK ADVISORY WRITE 1\n")
        lock = self.root / "gc.run"
        lock.touch()
        other = self.root / "other.run"
        other.touch()
        descriptor = process / "fd/19"
        command = ["/bin/bash", "--noprofile", "--norc", str(self.root / "gc-loop.sh")]
        source = timer.loop_identity() + "gc_proc_root=" + shlex.quote(str(process.parent)) + "\n"
        for arguments, target, expected in (
                (command, lock, 0), (command + ["--locked"], lock, 0),
                (command + ["unexpected"], lock, 1), (command[:-1], lock, 1),
                (command, other, 1), ([*command[:3], command[3] + " extra"], lock, 1)):
            with self.subTest(arguments=arguments, target=target):
                descriptor.unlink(missing_ok=True)
                descriptor.symlink_to(target)
                (process / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in arguments) + b"\0")
                result = run_script(source + "gc_loop_holders\n", options=("-eu",), env=self.env)
                self.assertEqual(result.code, expected, result.stderr)
