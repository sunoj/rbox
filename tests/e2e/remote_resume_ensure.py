# Remote resume preconditions for reset restoration, frozen stamps and lock timeouts.
# Reuses the synthetic task transport; Linux remote execution only.
import json
import os
import platform
import unittest

import remote_tasks
import remote_workflow
from process_support import FixtureCase


@unittest.skipUnless(os.environ.get("RBOX_REMOTE_E2E") == "1" and platform.system() == "Linux",
                     "E2E execution requires explicit opt-in on the remote Linux box")
class RemoteResumeEnsure(FixtureCase):
    setUp = remote_tasks.RemoteTasks.setUp
    install_transport = remote_tasks.RemoteTasks.install_transport
    command = remote_tasks.RemoteTasks.command
    prepare_tree = remote_tasks.RemoteTasks.prepare_tree
    commit = remote_tasks.RemoteTasks.commit
    submit = remote_tasks.RemoteTasks.submit
    status = remote_tasks.RemoteTasks.status

    def test_resume_reset_auto_ensures_before_accepting_frozen_task(self) -> None:
        task = self.submit(self.prepare_tree(), "echo", "restored")
        stamp = self.box_home / ".rbox/stamp"
        expected = stamp.read_text()
        stamp.unlink()
        state = self.local_home / "state/rbox/box-a.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"reset_pending": True}))
        executable = self.tools / "tailscale"
        source = executable.read_text()
        original = ('        sys.stderr.write("Run ensure first: synthetic bootstrap unavailable\\n")\n'
                    '        raise SystemExit(1)')
        replacement = (f'        sys.stdin.buffer.read()\n'
                       f'        Path({str(stamp)!r}).write_text({expected!r})\n'
                       '        sys.stdout.write("ensure complete\\n")\n'
                       '        raise SystemExit(0)')
        self.assertIn(original, source)
        executable.write_text(source.replace(original, replacement))
        self.command("resume", task).check()
        self.assertEqual(self.status(task, "--wait", "--timeout", "30")["state"], "SUCCEEDED")
        self.assertEqual(self.command("task-log", task).check().stdout, b"restored\n")
        self.assertFalse(json.loads(state.read_text())["reset_pending"])

    def test_resume_foreign_stamp_refuses_before_upload(self) -> None:
        task = self.submit(self.prepare_tree(), "true")
        (self.box_home / ".rbox/stamp").write_text("f" * 64)
        result = self.command("resume", task)
        self.assertEqual(result.code, 1, result.stderr)
        self.assertIn(b"run `rbox ensure box-a` explicitly", result.stderr)
        self.assertIn(b"different rbox/hiboss configuration", result.stderr)
        self.assertEqual(self.status(task)["state"], "LOCAL_PENDING")
        self.assertFalse((self.box_home / ".rbox/inbox").exists())

    def test_resume_frozen_stamp_survives_changed_client_config(self) -> None:
        task = self.submit(self.prepare_tree(), "echo", "frozen")
        stamp = self.box_home / ".rbox/stamp"
        original = stamp.read_text()
        with self.config.open("a") as stream:
            stream.write('packages=["git"]\n')
        self.command("resume", task).check()
        self.assertEqual(self.status(task, "--wait", "--timeout", "30")["state"], "SUCCEEDED")
        self.assertEqual(stamp.read_text(), original)
        self.assertEqual(self.command("task-log", task).check().stdout, b"frozen\n")

    def test_resume_changed_config_and_stamp_refuses_with_original_id(self) -> None:
        task = self.submit(self.prepare_tree(), "true")
        stamp = self.box_home / ".rbox/stamp"
        frozen = stamp.read_text().strip()
        stamp.write_text("f" * 64)
        with self.config.open("a") as stream:
            stream.write('packages=["git"]\n')
        result = self.command("resume", task)
        self.assertEqual(result.code, 1, result.stderr)
        self.assertIn(f"task {task} was frozen under stamp {frozen}".encode(), result.stderr)
        self.assertIn(b"this config computes", result.stderr)
        self.assertIn(("box has " + "f" * 64).encode(), result.stderr)
        self.assertEqual(stamp.read_text(), "f" * 64)
        self.assertEqual(self.status(task)["state"], "LOCAL_PENDING")
        self.assertFalse((self.box_home / ".rbox/inbox").exists())

    def test_resume_auto_ensure_lock_timeout_keeps_pending_and_names_holder(self) -> None:
        task = self.submit(self.prepare_tree(), "true")
        command, release = remote_workflow.RemoteWorkflow.held_command(self, "busy", "", "")
        job = self.command("run", "box-a", "--", *command).check().stdout.decode().strip()
        try:
            remote_workflow.RemoteWorkflow.waitfor(lambda: (self.box_home / "busy-started").exists())
            state = self.local_home / "state/rbox/box-a.json"
            data = json.loads(state.read_text())
            data["reset_pending"] = True
            state.write_text(json.dumps(data))
            stamp = self.box_home / ".rbox/stamp"
            original_stamp = stamp.read_text()
            stamp.unlink()
            executable = self.tools / "tailscale"
            source = executable.read_text()
            original = ('        sys.stderr.write("Run ensure first: synthetic bootstrap unavailable\\n")\n'
                        '        raise SystemExit(1)')
            replacement = ('        result = runner.run(["bash", "-s"], data=sys.stdin.buffer.read(),\n'
                           f'                            env=dict(os.environ, HOME={str(self.box_home)!r}))\n'
                           '        sys.stdout.buffer.write(result.stdout)\n'
                           '        sys.stderr.buffer.write(result.stderr)\n'
                           '        raise SystemExit(result.code)')
            self.assertIn(original, source)
            executable.write_text(source.replace(original, replacement))
            result = self.command("resume", task, "--lock-timeout", "1")
            self.assertEqual(result.code, 75, result.stderr)
            self.assertIn(b"Box lock not acquired within 1 s", result.stderr)
            self.assertIn(f"Lock holder: job {job}".encode(), result.stderr)
            self.assertEqual(self.status(task)["state"], "LOCAL_PENDING")
            self.assertFalse((self.box_home / ".rbox/inbox").exists())
            stamp.write_text(original_stamp)
            data["reset_pending"] = False
            state.write_text(json.dumps(data))
        finally:
            release.touch()
        self.command("wait", "box-a", job).check()


if __name__ == "__main__":
    if os.environ.get("RBOX_REMOTE_E2E") != "1" or platform.system() != "Linux":
        raise SystemExit("Run this suite only on the authorized remote Linux box")
    unittest.main()
