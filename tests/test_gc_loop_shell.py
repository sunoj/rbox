# Execute detached reclamation lifecycle and worker scripts under system Bash nounset.
# Uses real workers and locks in fake homes; never connects to or installs on a box.
from shell_support import run_script
import contextlib
import fcntl
import io
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from clean_support import CleanFixture
from gc_shell_support import alive, mock_gc, short_probe, waitfor
from rbox import admin, config, ensure, runner
from rbox.clean import timer
from rbox.remote import Remote
from shell_support import run_script

STAMP = "b" * 64


class GcLoopShellTests(CleanFixture):
    def setUp(self) -> None:
        super().setUp()
        mock_gc(self)
        self.env["RBOX_TEST_LEAK"] = "fixture"
        self.box = config.parse_box({"name": "box-a", "tools": {}})
        self.units = self.home / "units"
        self.library = self.home / "lib"
        self.units.mkdir()
        self.library.mkdir()
        self.addCleanup(patch.stopall)
        patch.multiple(timer, SYSTEMD_UNITS=str(self.units), LIBRARY=str(self.library)).start()
        patch.object(admin, "SYSTEM_PATH", str(self.bin)).start()
        environment = patch.dict(os.environ, {"HOME": str(self.home),
                                             "XDG_CONFIG_HOME": str(self.home / "config"),
                                             "XDG_STATE_HOME": str(self.home / "state"),
                                             "RBOX_CONFIG": ""})
        environment.start()

    def run_shell(self, source: str) -> runner.Result:
        result = runner.run(["/bin/bash", "-n"], data=source.encode(), env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        return run_script(source, options=('-eu',), env=self.env)

    def live_loop(self) -> None:
        result = self.run_shell(timer.probe(self.box))
        self.assertEqual(result.code, 0, (result.stderr, (self.root / "gc.log").read_text()))
        self.assertTrue(alive(self))

    def legacy_units(self) -> list[Path]:
        paths = [self.units / ("rbox-gc-builder." + suffix) for suffix in ("service", "timer")]
        paths.append(self.library / "rbox-gc-builder.sh")
        for path in paths:
            path.write_text("legacy fixture\n")
        return paths

    def test_install_without_systemctl_detaches_without_root_home_writes(self) -> None:
        paths = self.legacy_units()
        result = self.run_shell(timer.install(self.box).decode())
        self.assertEqual(result.code, 0, result.stderr)
        self.assertTrue(all(not path.exists() for path in paths))
        self.assertTrue((self.root / "gc-loop.sh").is_file())
        calls = (self.home / "runuser-calls").read_text()
        self.assertIn(f'env -i HOME={self.home} USER=builder LOGNAME=builder PATH=', calls)
        self.assertIn('/bin/bash --noprofile --norc -s', calls)
        self.assertFalse((self.home / "owners").exists())
        for name in ("gc.lock", "gc-loop.sh", "gc.log"):
            self.assertEqual((self.root / name).stat().st_mode & 0o777, 0o600)
        self.assertTrue(alive(self))

    def test_legacy_removal_with_systemctl_tolerates_container_manager_failure(self) -> None:
        paths = self.legacy_units()
        self.tool("systemctl", 'printf "%s\\n" "$*" >> "$HOME/systemctl-calls"\nexit 1\n')
        result = self.run_shell(timer.install(self.box).decode())
        self.assertEqual(result.code, 0, (result.stderr, (self.root / "gc.log").read_text()))
        self.assertTrue(all(not path.exists() for path in paths))
        self.assertEqual((self.home / "systemctl-calls").read_text().splitlines(), [
            "disable --now rbox-gc-builder.timer rbox-gc-builder.service", "daemon-reload"])

    def test_install_keeps_running_loop_without_starting_replacement(self) -> None:
        self.live_loop()
        result = self.run_shell(timer.install(self.box).decode())
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(len((self.home / "launches").read_text().splitlines()), 1)

    def test_changed_script_is_picked_up_by_exec_with_same_pid_and_lock(self) -> None:
        self.live_loop()
        pid = (self.home / "launches").read_text().strip()
        with patch.object(timer, "script", return_value='printf "%s\\n" "$RBOX_TEST_WORKER" > "$HOME/updated"'):
            result = self.run_shell(timer.install(self.box).decode())
        self.assertEqual(result.code, 0, result.stderr)
        waitfor(lambda: (self.home / "updated").exists())
        self.assertEqual((self.home / "updated").read_text().strip(), pid)
        self.assertEqual((self.home / "launches").read_text().splitlines(), [pid])
        self.assertTrue(alive(self))

    def test_children_do_not_inherit_lifetime_lock_fd(self) -> None:
        routine = 'if (: >&6) 2>/dev/null; then exit 19; fi\nprintf ready > "$HOME/child-ready"'
        with patch.object(timer, "script", return_value=routine):
            self.live_loop()
        waitfor(lambda: (self.home / "child-ready").exists())
        source = (self.root / "gc-loop.sh").read_text()
        source = source.replace('sleep 0.05 6>&-',
                                '/bin/bash -uc \'(: >&6) 2>/dev/null && exit 19; exit 73\' 6>&-')
        (self.home / "stop").touch()
        waitfor(lambda: not alive(self))
        (self.home / "stop").unlink()
        (self.root / "gc-loop.sh").write_text(source)
        result = self.run_worker(source)
        self.assertEqual(result.code, 73, result.stderr)

    def test_alive_probe_is_idempotent_without_rewriting_loop_or_stamp(self) -> None:
        self.live_loop()
        loop = self.root / "gc-loop.sh"
        (self.root / "stamp").write_text(STAMP)
        before = (loop.stat().st_mtime_ns, (self.root / "stamp").stat().st_mtime_ns)
        for _ in range(2):
            result = self.run_shell(timer.probe(self.box))
            self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(before, (loop.stat().st_mtime_ns, (self.root / "stamp").stat().st_mtime_ns))
        self.assertEqual(len((self.home / "launches").read_text().splitlines()), 1)

    def test_legacy_pid_file_is_ignored(self) -> None:
        (self.root / "gc.pid").write_text(str(os.getpid()))
        result = self.run_shell(timer.install(self.box).decode())
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual((self.root / "gc.pid").read_text(), str(os.getpid()))
        self.assertTrue(alive(self))

    def test_probe_finds_absolute_runuser_with_restricted_admin_path(self) -> None:
        self.env["PATH"] = "/nonexistent"
        result = self.run_shell(timer.probe(self.box))
        self.assertEqual(result.code, 0, result.stderr)
        self.assertTrue(alive(self))

    def test_concurrent_dead_loop_probes_start_only_one_loop(self) -> None:
        source = timer.probe(self.box)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(self.run_shell, (source, source)))
        for result in results:
            self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(len((self.home / "launches").read_text().splitlines()), 1)

    def test_concurrent_workers_enforce_singleton_for_their_lifetime(self) -> None:
        routine = 'printf "%s\\n" "$RBOX_TEST_WORKER" >> "$HOME/runs"'
        with patch.object(timer, "script", return_value=routine):
            path = self.root / "gc-loop.sh"
            path.write_text(timer.worker(self.box))
        with ThreadPoolExecutor(max_workers=2) as workers:
            source = (f'env -i HOME="$HOME" USER=builder LOGNAME=builder PATH="$PATH" '
                      f'setsid nohup /bin/bash -eu "{path}" </dev/null >/dev/null 2>&1 &')
            results = list(workers.map(self.run_shell, (source, source)))
        self.assertTrue(all(result.code == 0 for result in results))
        waitfor(lambda: (self.home / "runs").exists())
        waitfor(lambda: len((self.home / "launches").read_text().splitlines()) == 2)
        waitfor(lambda: len((self.home / "runs").read_text().splitlines()) >= 3)
        self.assertEqual(len(set((self.home / "runs").read_text().splitlines())), 1)

    def test_late_start_after_failed_probe_cannot_stack_with_retry(self) -> None:
        (self.home / "launch-delay").write_text("16")
        routine = 'printf "%s\\n" "$RBOX_TEST_WORKER" >> "$HOME/runs"'
        with patch.object(timer, "script", return_value=routine):
            source = short_probe(self.box)
        result = self.run_shell(source)
        self.assertNotEqual(result.code, 0)
        self.assertIn(b"loop failed to start", result.stderr)
        (self.home / "launch-delay").unlink()
        result = self.run_shell(source)
        self.assertEqual(result.code, 0, result.stderr)
        waitfor(lambda: len((self.home / "launches").read_text().splitlines()) == 2)
        waitfor(lambda: len((self.home / "runs").read_text().splitlines()) >= 3)
        self.assertEqual(len(set((self.home / "runs").read_text().splitlines())), 1)

    def test_lock_is_released_while_orphaned_routine_is_still_running(self) -> None:
        routine = ('printf ready > "$HOME/ready"\n'
                   'while [[ ! -e "$HOME/release-child" ]]; do sleep 0.05; done\n'
                   'printf done > "$HOME/done"')
        self.addCleanup((self.home / "release-child").touch)
        with patch.object(timer, "script", return_value=routine):
            path = self.root / "gc-loop.sh"
            path.write_text(timer.worker(self.box))
        process = subprocess.Popen(["/bin/bash", "-eu", str(path)], env=self.env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            waitfor(lambda: (self.home / "ready").exists())
            self.assertTrue(alive(self))
        finally:
            process.terminate()
            process.wait(timeout=5)
        self.assertFalse(alive(self))
        self.assertFalse((self.home / "done").exists())
        (self.home / "release-child").touch()
        waitfor(lambda: (self.home / "done").exists())

    def test_sets_id_fork_branch_also_keeps_exactly_one_worker(self) -> None:
        (self.home / "fork-launch").touch()
        self.live_loop()
        self.live_loop()
        self.assertEqual(len((self.home / "launches").read_text().splitlines()), 1)

    def test_atomic_update_replaces_script_symlink_without_touching_target(self) -> None:
        sentinel = self.home / "sentinel"
        sentinel.write_text("unchanged")
        (self.root / "gc-loop.sh").symlink_to(sentinel)
        self.live_loop()
        self.assertEqual(sentinel.read_text(), "unchanged")
        self.assertFalse((self.root / "gc-loop.sh").is_symlink())

    def test_legacy_removal_with_successful_systemctl(self) -> None:
        paths = self.legacy_units()
        self.tool("systemctl", 'printf "%s\\n" "$*" >> "$HOME/systemctl-calls"\n')
        result = self.run_shell(timer.install(self.box).decode())
        self.assertEqual(result.code, 0, result.stderr)
        self.assertTrue(all(not path.exists() for path in paths))
        self.assertEqual((self.home / "systemctl-calls").read_text().splitlines(), [
            "disable --now rbox-gc-builder.timer rbox-gc-builder.service", "daemon-reload"])

    def test_matching_stamp_ensure_restarts_dead_loop_and_preserves_stamp(self) -> None:
        self.live_loop()
        (self.home / "stop").touch()
        waitfor(lambda: not alive(self))
        (self.home / "stop").unlink()
        expected = ensure.stamp(self.box)
        (self.root / "stamp").write_text(expected + "\n")
        before = (self.root / "stamp").stat().st_mtime_ns
        remote = Remote(self.box)
        with patch.object(remote, "execute", side_effect=lambda command, **_: self.run_shell(command)) \
                as execute, patch.object(ensure, "State", return_value=remote.state), \
                patch.object(remote.state, "ensured"), patch.object(ensure, "prune_after_ensure"), \
                patch.object(ensure, "run_after_ensure"), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(ensure.ensure(remote), 0)
        self.assertEqual(execute.call_count, 1)
        self.assertIn("no-op", output.getvalue())
        self.assertEqual((self.root / "stamp").read_text(), expected + "\n")
        self.assertEqual(before, (self.root / "stamp").stat().st_mtime_ns)
        self.assertTrue(alive(self))
        self.assertEqual(len((self.home / "launches").read_text().splitlines()), 2)

    def test_matching_stamp_bootstrap_restarts_dead_loop_without_base_install(self) -> None:
        (self.root / "stamp").write_text(STAMP + "\n")
        result = self.run_shell(ensure.bootstrap(self.box, STAMP, False).decode())
        self.assertEqual(result.code, 0, result.stderr)
        self.assertIn(b"already ensured (no-op)\nensure complete", result.stdout)
        self.assertTrue(alive(self))

    def test_startup_failure_propagates_from_matching_stamp_probe(self) -> None:
        self.tool("setsid", "exit 17\n")
        (self.root / "stamp").write_text(STAMP + "\n")
        result = self.run_shell(short_probe(self.box) + '\nprintf "unexpected success"\n')
        self.assertNotEqual(result.code, 0)
        self.assertIn(b"loop failed to start", result.stderr)
        self.assertNotIn(b"unexpected success", result.stdout)

    def test_probe_failure_is_not_hidden_by_unset_errexit_in_ensure_transport(self) -> None:
        self.tool("setsid", "exit 17\n")
        source = short_probe(self.box) + '\nprintf "unexpected success"\n'
        result = run_script(source, env=self.env, options=('-u',))
        self.assertNotEqual(result.code, 0)
        self.assertIn(b"loop failed to start", result.stderr)
        self.assertNotIn(b"unexpected success", result.stdout)

    def test_worker_reclaims_from_home_and_sleeps_with_jitter_after_each_busy_skip(self) -> None:
        for busy in (None, self.root, self.root / "lock"):
            target = self.directory("target/demo")
            descriptor = os.open(busy, os.O_RDONLY) if busy else None
            try:
                if descriptor is not None:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch.object(admin, "SYSTEM_PATH", str(self.bin)):
                    source = timer.worker(replace(self.box, min_free_gib=0))
                result = self.run_worker(source.replace('sleep 0.05 6>&-', 'exit 73'))
            finally:
                if descriptor is not None:
                    os.close(descriptor)
            self.assertEqual(result.code, 73, result.stderr)
            self.assertEqual(target.exists(), busy is not None)
            if busy is not None:
                target.joinpath("data").unlink()
                target.rmdir()
            self.assertFalse(alive(self))

    def test_worker_retries_after_failed_reclamation_pass(self) -> None:
        routine = 'printf pass >> "$HOME/passes"\nexit 17\n'
        with patch.object(timer, "script", return_value=routine):
            source = timer.worker(self.box)
        source = source.replace('sleep 0.05 6>&-',
                                '[[ "$(cat "$HOME/passes")" != passpass ]] || exit 73\n    sleep 0.05 6>&-')
        result = self.run_worker(source)
        self.assertEqual(result.code, 73, result.stderr)
        self.assertEqual((self.home / "passes").read_text(), "passpass")

    def run_worker(self, source: str) -> runner.Result:
        path = self.root / "gc-loop.sh"
        path.write_text(source)
        return runner.run(["/bin/bash", "-eu", str(path)], env=self.env, timeout=10)
