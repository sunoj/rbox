# Regress waiting GC workers and large transitional procfs observations.
# Hermetic fixtures use real Bash lifetime locks and modeled Linux metadata; stdlib only.
import contextlib
import io
import os
import shlex
import subprocess
from pathlib import Path
from unittest.mock import patch

from clean_support import CleanFixture
from gc_shell_support import mock_gc, waitfor
from rbox import admin, config, ensure
from rbox.clean import timer
from rbox.remote import Remote
import test_gc_liveness_identity as identity_tests


class GcIdentityScanTests(CleanFixture):
    run_shell = identity_tests.GcLivenessIdentityTests.run_shell
    live_loop = identity_tests.GcLivenessIdentityTests.live_loop
    holder = identity_tests.GcLivenessIdentityTests.holder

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

    def modeled_probe(self, proc: Path) -> str:
        source = timer.lock_probe()
        source = source.replace(
            'gc_refresh_proc() { gc_proc_root=$(python3 "$HOME/proc-adapter.py"); }',
            'gc_refresh_proc() { gc_proc_root=' + shlex.quote(str(proc)) + '; }')
        source = source.replace('gc_refresh_proc() { gc_proc_root=/proc; }',
                                'gc_refresh_proc() { gc_proc_root=' + shlex.quote(str(proc)) + '; }')
        return source

    def modeled_loop(self, proc: Path, pid: int = 999999) -> Path:
        process = proc / str(pid)
        (process / "fd").mkdir(parents=True)
        (process / "fdinfo").mkdir()
        (process / "fd/6").symlink_to(self.root / "gc.run")
        (process / "fdinfo/6").write_text(f"lock: 1: FLOCK ADVISORY WRITE {pid}\n")
        args = ["/bin/bash", "--noprofile", "--norc", str(self.root / "gc-loop.sh")]
        (process / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in args) + b"\0")
        return process

    def test_large_transition_scan_rechecks_empty_cmdline_after_deadline(self) -> None:
        proc = self.home / "large-proc"
        shared = self.home / "unrelated-fds"
        shared.mkdir()
        other = self.root / "other.run"
        other.touch()
        for fd in range(128):
            (shared / str(fd)).symlink_to(other)
        for pid in range(100000, 103000):
            process = proc / str(pid)
            process.mkdir(parents=True)
            (process / "fd").symlink_to(shared, target_is_directory=True)
            (process / "cmdline").write_bytes(b"unrelated\0")
        self.modeled_loop(proc)
        source = self.modeled_probe(proc).replace("gc_loop_command()", "gc_exact_loop_command()", 1)
        source += '''gc_loop_command() {
    gc_exact_loop_command || return 1
    if [[ ! -e "$HOME/empty-observation" ]]; then
        printf ready > "$HOME/empty-observation"
        sleep 3
        return 1
    fi
    return 0
}
gc_alive
'''
        path = self.root / "gc-loop.sh"
        path.symlink_to(self.home / "holder.sh")
        with self.holder(["/bin/bash", "--noprofile", "--norc", str(path)]):
            result = self.run_shell(source)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertTrue((self.home / "empty-observation").exists())

    def test_waiting_exact_worker_cannot_make_unrelated_holder_alive(self) -> None:
        path = self.root / "gc-loop.sh"
        with patch.object(timer, "script", return_value='printf ran > "$HOME/ran"'):
            source = timer.worker(self.box).replace('flock -w 10 -E 75 6',
                                                  'printf waiting > "$HOME/waiting"\nflock -w 10 -E 75 6')
        path.write_text(source)
        with self.holder() as holder:
            worker = subprocess.Popen(["/bin/bash", "--noprofile", "--norc", str(path)], env=self.env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(worker.wait, timeout=30)
            self.addCleanup((self.home / "stop").touch)
            waitfor(lambda: (self.home / "waiting").exists())
            (self.root / "stamp").write_text(ensure.stamp(self.box) + "\n")
            remote = Remote(self.box)
            with patch.object(remote, "execute", side_effect=lambda command, **_: self.run_shell(command)), \
                    patch.object(ensure, "prune_after_ensure"), patch.object(ensure, "run_after_ensure"), \
                    contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, "gc.run is held by a non-loop process") as error:
                    ensure.ensure(remote, lock_timeout=1)
            self.assertIn(str(holder.pid), str(error.exception))
            self.assertIsNone(holder.poll())
            self.assertFalse((self.home / "ran").exists())
            self.assertNotIn("ensure_stamp", remote.state.data)
            self.assertFalse((self.home / "launches").exists())
            # Let the waiting worker exit through its normal loop when the holder releases.
            (self.home / "stop").touch()
