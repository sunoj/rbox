# Remote-only legacy cancel CLI regressions with real workers and command groups.
# Reuses isolated fixture homes and transport; never signals another workload.
import fcntl
import json
import os
import platform
import signal
import sys
import unittest
from pathlib import Path

from rbox import jobs, runner, scheduling
import remote_workflow
import workflow_transport
from process_support import FixtureCase


@unittest.skipUnless(os.environ.get("RBOX_REMOTE_E2E") == "1" and platform.system() == "Linux",
                     "E2E requires opt-in on the remote Linux box")
class RemoteCancel(FixtureCase):
    setUp = remote_workflow.RemoteWorkflow.setUp
    install_transport = remote_workflow.RemoteWorkflow.install_transport
    command = remote_workflow.RemoteWorkflow.command

    def start(self, *command: str) -> str:
        return self.command("run", "box-a", "--repo", "demo", "--", *command).check().stdout.decode().strip()

    def stopped(self, pid: int) -> bool:
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
        except FileNotFoundError:
            return True

    def test_cancel_drains_stopped_group_children_releases_slot_and_wait_returns_79(self) -> None:
        source = self.box_home / "group.py"
        source.write_text('import os, signal, subprocess, sys\nfrom pathlib import Path\n'
                          'from threading import Event\n'
                          'child = subprocess.Popen([sys.executable, "-c", '
                          '"import signal; from threading import Event; '
                          'signal.signal(signal.SIGTERM, signal.SIG_IGN); Event().wait(600)"])\n'
                          'Path.home().joinpath("pids").write_text(f"{os.getpid()} {child.pid}")\n'
                          'os.killpg(0, signal.SIGSTOP)\nEvent().wait(600)\n')
        key = self.start("python3", str(source))
        workflow_transport.waitfor(lambda: (self.box_home / "pids").exists(), timeout=15)
        pids = list(map(int, (self.box_home / "pids").read_text().split()))
        job = self.box_home / ".rbox/jobs" / key
        cancelled = self.command("cancel", "box-a", key, "--timeout", "15")
        self.assertEqual(cancelled.code, 79, cancelled.stderr)
        self.assertIn(b"cancelled by", cancelled.stdout)
        self.assertEqual((job / "state").read_text(), "cancelled\n")
        self.assertEqual((job / "exit").read_text(), "143\n")
        workflow_transport.waitfor(lambda: all(self.stopped(pid) for pid in pids), timeout=10)
        for lock in [self.box_home / ".rbox/lock", *(self.box_home / ".rbox/locks").glob("*")]:
            with lock.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self.command("wait", "box-a", key).code, 79)
        self.assertIn(b"cancelled by", self.command("log", "box-a", key).stderr)
        self.assertEqual(self.command("cancel", "box-a", key).code, 79)
        next_job = self.start("true")
        self.command("wait", "box-a", next_job, "--timeout", "15").check()

    def test_other_host_refused_job_lives_and_finished_result_is_unchanged(self) -> None:
        command, release = workflow_transport.held_command(self.box_home, "held", ":", "exit 23")
        key = self.start(*command)
        workflow_transport.waitfor(lambda: (self.box_home / "held-started").exists(), timeout=15)
        job = self.box_home / ".rbox/jobs" / key
        owner = (job / "client").read_text()
        (job / "client").write_text("box-b\n")
        refused = self.command("cancel", "box-a", key)
        self.assertEqual(refused.code, 77, refused.stderr)
        self.assertIn(b"client host box-b", refused.stderr)
        self.assertFalse((job / "cancel").exists())
        self.assertFalse((job / "exit").exists())
        os.kill(int((job / "pid").read_text()), 0)
        (job / "client").write_text(owner)
        release.touch()
        self.assertEqual(self.command("wait", "box-a", key, "--timeout", "15").code, 23)
        before = (job / "exit").read_bytes()
        self.assertEqual(self.command("cancel", "box-a", key).code, 23)
        self.assertEqual((job / "exit").read_bytes(), before)
        self.assertFalse((job / "state").exists())

    def test_queued_cancel_completes_job_and_prints_waiting_job_id(self) -> None:
        command, release = workflow_transport.held_command(self.box_home, "holder", ":", ":")
        holder = self.start(*command)
        workflow_transport.waitfor(lambda: (self.box_home / "holder-started").exists(), timeout=15)
        output = self.root / "queued-output"
        executable = Path(remote_workflow.__file__).resolve().parents[2] / "bin/rbox"
        process = runner.spawn([sys.executable, str(executable), "run", "box-a", "--repo", "demo",
                                "--", "touch", str(self.box_home / "never-started")],
                               env=self.environment, output=output)
        try:
            queue = self.box_home / ".rbox/queue"
            workflow_transport.waitfor(lambda: any(queue.glob("*")), timeout=15)
            key = next(queue.glob("*")).name
            workflow_transport.waitfor(lambda: key in output.read_text(), timeout=15)
            refused = json.loads((queue / key).read_text())
            owner = refused["client_host"]
            refused["client_host"] = "box-b"
            (queue / key).write_text(json.dumps(refused))
            self.assertEqual(self.command("cancel", "box-a", key).code, 77)
            refused["client_host"] = owner
            (queue / key).write_text(json.dumps(refused))
            self.assertEqual(self.command("cancel", "box-a", key).code, 79)
            self.assertEqual(process.wait(timeout=15), 79, output.read_text())
            self.assertIn(f"rbox: job {key} cancelled before start", output.read_text())
            self.assertEqual(self.command("cancel", "box-a", key).code, 79)
        finally:
            release.touch()
            process.wait(timeout=30)
        self.command("wait", "box-a", holder, "--timeout", "15").check()
        self.assertFalse((self.box_home / "never-started").exists())
        self.assertEqual((self.box_home / ".rbox/jobs" / key / "state").read_text(), "cancelled\n")

    def test_natural_completion_wins_term_race_after_completion_trap_starts(self) -> None:
        key = "a" * 32
        job = self.box_home / ".rbox/jobs" / key
        job.mkdir(parents=True)
        (job / "tmp").mkdir()
        worker = jobs.worker(key, "~", ["sh", "-c", "exit 23"], repo="demo")
        # Pause inside completion after TERM is ignored, before drain and publication.
        worker = worker.replace("    rbox_stop_command\n",
                                '    touch "$HOME/completing"\n'
                                '    read -r _ < "$HOME/release-completion"\n'
                                '    rbox_stop_command\n', 1)
        os.mkfifo(self.box_home / "release-completion")
        source = self.box_home / "worker.sh"
        source.write_text('exec 9>"$HOME/.rbox/lock"\n' + scheduling.acquire(5, key, "demo") + worker)
        process = runner.spawn(["/bin/bash", str(source)], env=dict(os.environ, HOME=str(self.box_home)),
                               output=self.root / "worker-output")
        try:
            workflow_transport.waitfor(lambda: (self.box_home / "completing").exists(), timeout=15)
            pending = self.command("cancel", "box-a", key, "--timeout", "0.2")
            self.assertEqual(pending.code, 75, pending.stderr)
        finally:
            with (self.box_home / "release-completion").open("w") as stream:
                stream.write("finish\n")
            self.assertEqual(process.wait(timeout=15), 23)
        self.assertEqual(self.command("cancel", "box-a", key).code, 23)
        self.assertEqual((job / "exit").read_text(), "23\n")
        self.assertFalse((job / "state").exists())

    def test_repeated_term_at_completion_entry_drains_live_group(self) -> None:
        key = "c" * 32
        job = self.box_home / ".rbox/jobs" / key
        job.mkdir(parents=True)
        (job / "tmp").mkdir()
        command = ['python3', '-c',
                   'import os, signal; from pathlib import Path; from threading import Event; '
                   'signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                   'Path.home().joinpath("command-pid").write_text(str(os.getpid())); Event().wait(600)']
        worker = jobs.worker(key, "~", command, repo="demo")
        worker = worker.replace('complete_job() {\n',
                                'complete_job() {\n    kill -TERM $$\n    kill -TERM $$\n', 1)
        source = self.box_home / "repeated-worker.sh"
        source.write_text('exec 9>"$HOME/.rbox/lock"\n' + scheduling.acquire(5, key, "demo") + worker)
        process = runner.spawn(["/bin/bash", str(source)], env=dict(os.environ, HOME=str(self.box_home)),
                               output=self.root / "repeated-output")
        try:
            workflow_transport.waitfor(lambda: (self.box_home / "command-pid").exists(), timeout=15)
            command_pid = int((self.box_home / "command-pid").read_text())
            (job / "cancel").touch()
            os.kill(int((job / "pid").read_text()), signal.SIGTERM)
            self.assertEqual(process.wait(timeout=20), 143)
            self.assertEqual((job / "exit").read_text(), "143\n")
            self.assertEqual((job / "state").read_text(), "cancelled\n")
            workflow_transport.waitfor(lambda: self.stopped(command_pid), timeout=10)
        finally:
            if process.poll() is None:
                os.kill(process.pid, signal.SIGTERM)
                process.wait(timeout=20)
