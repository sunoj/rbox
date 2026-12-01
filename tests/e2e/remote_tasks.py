# Remote CLI acceptance tests for durable submission, deduplication and worker independence.
# Uses isolated homes and the existing synthetic transport; Linux remote execution only.
import json
import concurrent.futures
import os
import platform
import sqlite3
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch

import remote_workflow
from rbox import runner
from process_support import FixtureCase
from rbox import admin, config, ensure


@unittest.skipUnless(os.environ.get("RBOX_REMOTE_E2E") == "1" and platform.system() == "Linux",
                     "E2E execution requires explicit opt-in on the remote Linux box")
class RemoteTasks(FixtureCase):
    setUp = remote_workflow.RemoteWorkflow.setUp
    install_transport = remote_workflow.RemoteWorkflow.install_transport
    command = remote_workflow.RemoteWorkflow.command
    prepare_tree = remote_workflow.RemoteWorkflow.prepare_tree
    commit = remote_workflow.RemoteWorkflow.commit

    def submit(self, tree: Path, *command: str) -> str:
        return self.command("submit", "box-a", str(tree), "--", *command).check().stdout.decode().strip()

    def status(self, task: str, *options: str) -> dict[str, object]:
        return json.loads(self.command("task", task, *options).check().stdout)

    def test_local_submission_freezes_edits_before_later_delivery(self) -> None:
        tree = self.prepare_tree()
        (tree / "tracked.txt").write_text("accepted edit")
        task = self.submit(tree, "cat", "tracked.txt")
        self.assertEqual(self.status(task)["state"], "LOCAL_PENDING")
        self.assertFalse((self.box_home / ".rbox/inbox").exists())
        (tree / "tracked.txt").write_text("later edit")
        self.command("resume", task).check()
        result = self.status(task, "--wait", "--timeout", "30")
        self.assertEqual(result["state"], "SUCCEEDED")
        self.assertEqual(result["command_exit"], 0)
        self.assertIn(b"accepted edit", self.command("task-log", task).check().stdout)
        self.assertNotIn(b"later edit", self.command("task-log", task).check().stdout)
        shutil.rmtree(self.box_home / ".rbox/jobs" / task)
        self.assertIn(b"accepted edit", self.command("task-log", task).check().stdout)

    def test_local_inventory_and_discard_block_later_delivery(self) -> None:
        tree = self.prepare_tree()
        task = self.submit(tree, "true")
        records = json.loads(self.command("tasks", "--box", "box-a", "--state", "LOCAL_PENDING",
                                          "--limit", "1", "--json").check().stdout)
        self.assertEqual(records[0]["id"], task)
        self.command("task-discard", task).check()
        self.assertEqual(self.status(task)["state"], "DISCARDED")
        self.assertEqual(self.command("resume", task).code, 1)
        self.assertFalse((self.box_home / ".rbox/inbox").exists())

    def test_rebinding_delivers_original_payload_and_refuses_after_receipt(self) -> None:
        self.config.write_text('[[box]]\nname="box-a"\n[[box]]\nname="box-b"\n')
        tree = self.prepare_tree()
        (tree / "tracked.txt").write_text("frozen edit")
        task = self.submit(tree, "cat", "tracked.txt")
        before = self.status(task)
        (tree / "tracked.txt").write_text("later edit")
        with patch.dict(os.environ, {admin.OVERRIDE: str(self.tools)}):
            stamp = ensure.stamp(config.Box(config.BoxName("box-b")))
        (self.box_home / ".rbox/stamp").write_text(stamp)
        receipt = json.loads(self.command("resume", task, "--box", "box-b").check().stdout)
        self.assertEqual(receipt["box"], "box-b")
        self.assertEqual(receipt["payload_hash"], before["payload_hash"])
        self.status(task, "--wait", "--timeout", "30")
        self.assertEqual(self.command("task-log", task).check().stdout, b"frozen edit")
        self.assertEqual(self.command("task-discard", task).code, 1)
        self.assertEqual(self.command("resume", task, "--box", "box-a").code, 1)

    def test_accepted_task_waits_for_lock_without_submitting_client(self) -> None:
        tree = self.prepare_tree()
        hold = self.command("run", "box-a", "--", "sleep", "6").check().stdout.decode().strip()
        task = self.submit(tree, "sh", "-c", 'echo queued; echo once >> "$HOME/invocations"')
        self.command("resume", task).check()
        self.assertIn(self.status(task)["state"], ("QUEUED", "PREPARING"))
        self.command("wait", "box-a", hold).check()
        self.status(task, "--wait", "--timeout", "30")
        self.assertEqual((self.box_home / "invocations").read_text(), "once\n")

    def test_duplicate_delivery_never_launches_another_attempt(self) -> None:
        tree = self.prepare_tree()
        task = self.submit(tree, "sh", "-c", 'echo once >> "$HOME/invocations"; echo tail; exit 7')
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.command("resume", task), range(2)))
        for result in results:
            result.check()
        result = self.command("task", task, "--wait", "--timeout", "30")
        self.assertEqual(result.code, 7, result.stderr)
        self.assertEqual(json.loads(result.stdout)["command_exit"], 7)
        self.command("resume", task).check()
        self.assertEqual((self.box_home / "invocations").read_text(), "once\n")

    def test_wait_timeout_is_observation_only_and_log_collection_resumes(self) -> None:
        tree = self.prepare_tree()
        task = self.submit(tree, "sh", "-c", "echo early; sleep 4; echo late")
        self.command("resume", task).check()
        result = self.command("task", task, "--wait", "--timeout", "0.1")
        self.assertEqual(result.code, 124, result.stderr)
        self.assertIsNone(json.loads(result.stdout)["command_exit"])
        self.command("task-log", task).check()
        self.status(task, "--wait", "--timeout", "30")
        collected = self.command("task-log", task).check().stdout
        self.assertEqual(collected, b"early\nlate\n")
        self.assertEqual(self.command("task-log", task).check().stdout, collected)

    def test_lost_acceptance_acknowledgement_recovers_original_without_duplicate(self) -> None:
        tree = self.prepare_tree()
        task = self.submit(tree, "sh", "-c", 'echo once >> "$HOME/invocations"')
        executable = self.tools / "tailscale"
        script = executable.read_text().replace("import os, sys", "import os, sys, shlex")
        marker = self.root / "lost-ack"
        fault = f'''    if shlex.split(args[2])[3:4] == ["accept"] and not Path({str(marker)!r}).exists():
        Path({str(marker)!r}).write_text("lost")
        raise SystemExit(255)
'''
        executable.write_text(script.replace("    sys.stdout.buffer.write(result.stdout)",
                                             fault + "    sys.stdout.buffer.write(result.stdout)"))
        result = self.command("resume", task)
        self.assertEqual(result.code, 75, result.stderr)
        self.assertTrue(marker.exists())
        self.command("resume", task).check()
        self.status(task, "--wait", "--timeout", "30")
        self.assertEqual((self.box_home / "invocations").read_text(), "once\n")

    def test_interrupted_start_is_unknown_and_never_requeued(self) -> None:
        tree = self.prepare_tree()
        hold = self.command("run", "box-a", "--", "sleep", "4").check().stdout.decode().strip()
        task = self.submit(tree, "sh", "-c", 'echo forbidden >> "$HOME/invocations"')
        self.command("resume", task).check()
        database = self.box_home / ".rbox/inbox/tasks.sqlite"
        with sqlite3.connect(database) as connection:
            connection.execute("UPDATE tasks SET state='STARTING', pid=0 WHERE id=?", (task,))
        self.command("wait", "box-a", hold).check()
        result = self.command("task", task, "--wait", "--timeout", "30")
        self.assertEqual(result.code, 76, result.stderr)
        self.assertEqual(json.loads(result.stdout)["state"], "UNKNOWN")
        self.command("resume", task).check()
        self.assertFalse((self.box_home / "invocations").exists())

    def test_interrupted_payload_resumes_from_partial_and_executes_once(self) -> None:
        tree = self.prepare_tree()
        (tree / "large.bin").write_bytes(os.urandom(5 * 1024 ** 2))
        runner.run(["git", "add", "large.bin"], cwd=tree).check()
        self.commit(tree, "Large synthetic payload")
        task = self.submit(tree, "sh", "-c", 'echo once >> "$HOME/invocations"')
        executable = self.tools / "tailscale"
        script = executable.read_text().replace("import os, sys", "import os, sys, shlex")
        marker = self.root / "dropped-chunk"
        fault = f'''    payload = sys.stdin.buffer.read()
    request = shlex.split(args[2])
    drop = request[3:4] == ["chunk"] and int(request[7]) > 0 and not Path({str(marker)!r}).exists()
    if drop:
        Path({str(marker)!r}).write_text(request[7])
        payload = payload[:1024]
'''
        script = script.replace("    with tempfile.TemporaryDirectory() as temporary:",
                                fault + "    with tempfile.TemporaryDirectory() as temporary:")
        script = script.replace("data=sys.stdin.buffer.read()", "data=payload")
        script = script.replace("    sys.stdout.buffer.write(result.stdout)",
                                "    if drop:\n        raise SystemExit(255)\n"
                                "    sys.stdout.buffer.write(result.stdout)")
        executable.write_text(script)
        failed = self.command("resume", task)
        self.assertEqual(failed.code, 75, failed.stderr)
        self.assertIn(b"delivery unconfirmed; original task retained", failed.stderr)
        self.assertEqual(self.status(task)["state"], "LOCAL_PENDING")
        partials = list((self.box_home / ".rbox").glob(f"sync.task-{task}-*/payload.tar.gz"))
        self.assertEqual(len(partials), 1)
        offset = int(marker.read_text())
        self.assertEqual(partials[0].stat().st_size, offset)
        resumed = self.command("resume", task).check()
        self.assertIn(f"resume: {offset} / ".encode(), resumed.stderr)
        self.status(task, "--wait", "--timeout", "30")
        self.assertEqual((self.box_home / "invocations").read_text(), "once\n")
        self.assertFalse(partials[0].parent.exists())

    def test_coordinator_restart_keeps_the_live_original_attempt(self) -> None:
        tree = self.prepare_tree()
        source = '''import json, os, signal, time
from pathlib import Path
home = Path.home()
with (home / "invocations").open("a") as stream:
    stream.write("once\\n")
identity = json.loads((home / ".rbox/inbox/coordinator.json").read_text())
os.kill(identity["pid"], signal.SIGKILL)
time.sleep(3)
print("survived")
'''
        task = self.submit(tree, "python3", "-c", source)
        self.command("resume", task).check()
        result = self.status(task, "--wait", "--timeout", "30")
        self.assertEqual(result["state"], "SUCCEEDED")
        self.assertEqual((self.box_home / "invocations").read_text(), "once\n")
        self.assertEqual(self.command("task-log", task).check().stdout, b"survived\n")


if __name__ == "__main__":
    if os.environ.get("RBOX_REMOTE_E2E") != "1" or platform.system() != "Linux":
        raise SystemExit("Run this suite only on the authorized remote Linux box")
    unittest.main()
