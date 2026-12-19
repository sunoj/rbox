# Launcher cancellation across real lock waits, disk admission and ordinary cleanup selection.
# Uses isolated managed trees, real Bash and the existing Linux command adapters.
import contextlib
import fcntl
import io
import os
import signal
import subprocess
import time
from unittest.mock import Mock, patch

from clean_support import ABOVE_FLOOR_KIB, CleanFixture
from process_support import waitfor
from rbox import config, job_cancel, jobs, scheduling
from rbox.scheduling import cancellation
from shell_support import run_script

KEY = "a" * 32


class CancelPhases(CleanFixture):
    def source(self, guard: str = ":\n", lock_timeout: float = 30) -> str:
        remote = Mock(box=config.Box(config.BoxName("box-a")))
        with patch.object(scheduling, "client_host", return_value="box-a"), \
                patch.object(scheduling, "maintenance", return_value=""), \
                patch.object(jobs, "guard_script", return_value=guard):
            return jobs.launch_script(remote, KEY, "demo", "fixture", "exit 99",
                                      "~/.rbox/work/demo/current", 1, lock_timeout)

    def launch(self, source: str) -> subprocess.Popen[bytes]:
        path = self.base / "launch.sh"
        path.write_text(source)
        output = (self.base / "output").open("wb")
        self.addCleanup(output.close)
        environment = dict(self.env, PATH=str(self.bin) + os.pathsep + os.environ["PATH"])
        process = subprocess.Popen(["/bin/bash", str(path)], env=environment,
                                   stdout=output, stderr=output)
        self.addCleanup(self.stop, process)
        return process

    def stop(self, process: subprocess.Popen[bytes]) -> None:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)

    def assert_cancelled(self, process: subprocess.Popen[bytes]) -> None:
        start = time.monotonic()
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=1.5), 79, (self.base / "output").read_text())
        self.assertLess(time.monotonic() - start, 1.1)
        job = self.root / "jobs" / KEY
        self.assertEqual((job / "state").read_text(), "cancelled\n")
        self.assertEqual((job / "log").read_text(), f"rbox: job {KEY} cancelled before start\n")
        self.assertFalse((job / "pid").exists())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cancellation.request(self.root, KEY, "box-a"), 79)
        result = run_script(job_cancel.status('"$HOME/.rbox/jobs/' + KEY + '"'), env=self.env)
        self.assertEqual(result.stdout, b"cancelled:box-a\n")

    def test_term_while_box_lock_blocked_is_prompt_and_completed_job_is_reclaimed(self) -> None:
        with (self.root / "lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            process = self.launch(self.source())
            self.assertTrue(waitfor(lambda: b"waiting for lock" in
                                     (self.base / "output").read_bytes(), 5, .01))
            self.assert_cancelled(process)
        stale = self.directory("work/other/stale", checkout=True)
        job = self.root / "jobs" / KEY
        self.age(job)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(job.exists())
        self.assertFalse(stale.exists())

    def test_term_during_real_admission_waits_for_admission_then_stops_before_mkdir(self) -> None:
        # Block the real admission disk probe, after acquisition published the holder.
        marker = self.home / "admission"
        finished = self.home / "admission-finished"
        self.tool("df", f'touch "{marker}"\nread -r _ < "{self.home}/release"\ntouch "{finished}"\n')
        os.mkfifo(self.home / "release")
        process = self.launch(self.source())
        self.assertTrue(waitfor(marker.exists, 5, .01))
        self.assertFalse((self.root / "queue" / KEY).exists())
        self.assertFalse((self.root / "jobs" / KEY).exists())
        with patch.object(cancellation, "alive", side_effect=bool), \
                patch.object(cancellation, "terminate",
                             side_effect=lambda pid, _: os.kill(pid, signal.SIGTERM)):
            self.assertIsNone(cancellation.request(self.root, KEY, "box-a"))
        # Admission is never signalled mid-cleanup; the launch ends only after it returns.
        with self.assertRaises(subprocess.TimeoutExpired):
            process.wait(timeout=0.5)
        (self.home / "release").write_text("\n")
        self.assertEqual(process.wait(timeout=5), 79)
        self.assertTrue(finished.exists())
        self.assertEqual((self.root / "jobs" / KEY / "state").read_text(), "cancelled\n")

    def test_refused_guard_and_disk_admission_leave_no_job_directory(self) -> None:
        for guard in ("exit 69\n", "exit 76\n"):
            process = self.launch(self.source(guard))
            self.assertEqual(process.wait(timeout=5), int(guard.split()[1]))
            self.assertFalse((self.root / "jobs" / KEY).exists())

    def test_real_admission_reclaims_stale_checkout_before_job_creation(self) -> None:
        stale = self.directory("work/other/stale", checkout=True)
        # Pin the probe above the default floor; the host disk must not decide admission.
        self.tool("df", "printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n"
                  f"fixture 99999999 1 {ABOVE_FLOOR_KIB} 1%% /\\n'\n")
        # Stop immediately after admission; no worker or placeholder job is needed.
        source = self.source()
        boundary = source.index("trap ':' TERM INT", source.index("rbox_run /bin/bash <<"))
        process = self.launch(source[:boundary] + "exit 0\n")
        self.assertEqual(process.wait(timeout=10), 0, (self.base / "output").read_text())
        self.assertFalse(stale.exists())
        self.assertFalse((self.root / "jobs" / KEY).exists())

    def test_term_while_slot_helper_blocked_is_prompt(self) -> None:
        (self.root / "locks").mkdir()
        with (self.root / "locks/repo-demo.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            process = self.launch(self.source())
            self.assertTrue(waitfor(lambda: b"waiting for lock" in
                                     (self.base / "output").read_bytes(), 5, .01))
            self.assert_cancelled(process)
        self.assertIn(KEY, (self.base / "output").read_text())
        self.assertEqual(list(self.root.glob("slot-*.tmp")), [])

    def test_lock_timeout_removes_temporary_slot_output_without_creating_job(self) -> None:
        (self.root / "locks").mkdir()
        with (self.root / "locks/repo-demo.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            process = self.launch(self.source(lock_timeout=0))
            self.assertEqual(process.wait(timeout=5), 75)
        self.assertEqual(list(self.root.glob("slot-*.tmp")), [])
        self.assertFalse((self.root / "jobs" / KEY).exists())
