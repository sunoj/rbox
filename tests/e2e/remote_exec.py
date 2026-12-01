# Remote-only exec acceptance tests with isolated checkouts and job homes.
# Extends the remote workflow fixture; uses stdlib concurrency and runner.
import concurrent.futures
import re
import sys
import subprocess
import unittest

import remote_workflow


class RemoteExec(remote_workflow.RemoteWorkflow):
    def test_concurrent_exec_waits_for_lock_and_keeps_separate_checkouts(self) -> None:
        tree = self.prepare_tree()
        command, release = self.held_command("first", "", "echo done-1")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.command, "exec", "box-a", str(tree), "--to", "~/caller-1",
                                "--", *command)
            try:
                self.waitfor(lambda: (self.box_home / "first-started").exists())
                second = pool.submit(self.command, "exec", "box-a", str(tree), "--to", "~/caller-2",
                                     "--", "echo", "done-2")
                self.waitfor(lambda: any((self.box_home / ".rbox/queue").glob("*")))
                self.assertFalse(first.done())
                self.assertFalse(second.done())
                self.assertFalse((self.box_home / "caller-2").exists())
            finally:
                release.touch()
            outputs = [first.result().check().stdout, second.result().check().stdout]
        for index, output in enumerate(outputs, 1):
            self.assertIn(f"done-{index}\n".encode(), output)
            self.assertNotIn(f"done-{3 - index}\n".encode(), output)
            self.assertIn(b"exited with code 0", output)
            self.assertTrue((self.box_home / f"caller-{index}/tracked.txt").exists())

    def test_exec_timeout_leaves_job_running_and_wait_can_finish(self) -> None:
        tree = self.prepare_tree()
        command, release = self.held_command("timeout", "", "")
        try:
            result = self.command("exec", "box-a", str(tree), "--timeout", "5", "--", *command)
        finally:
            release.touch()
        self.assertEqual(result.code, 124)
        match = re.search(rb"rbox: job ([a-f0-9]{32}) still running after 5 s; "
                          rb"the job continues on the box", result.stderr)
        self.assertIsNotNone(match, result.stderr)
        job = match[1].decode()
        self.assertNotIn(b"exited with code", result.stdout)
        self.command("wait", "box-a", job).check()
        self.assertIn(b"exited with code 0", self.command("log", "box-a", job).check().stdout)

    def test_exec_preserves_exit_codes_tail_and_environment(self) -> None:
        tree = self.prepare_tree()
        for code in (7, 124, 75):
            result = self.command("exec", "box-a", str(tree), "--", "sh", "-c", f"echo tail; exit {code}")
            self.assertEqual(result.code, code)
            self.assertIn(b"tail\n", result.stdout)
            self.assertTrue(result.stdout.endswith(f"exited with code {code}\n".encode()))
        target = "/home/builder/.rbox/target/demo"
        result = self.command("exec", "box-a", str(tree), "--env", f"CARGO_TARGET_DIR={target}",
                              "--", "sh", "-c", "echo $CARGO_TARGET_DIR").check()
        self.assertIn(target.encode() + b"\n", result.stdout)

    def test_sync_and_run_lock_timeouts_return_tempfail(self) -> None:
        tree = self.prepare_tree()
        command, release = self.held_command("locked", "", "")
        job = self.command("run", "box-a", "--", *command).check().stdout.decode().strip()
        try:
            self.waitfor(lambda: (self.box_home / "locked-started").exists())
            for args in (("sync", "box-a", str(tree)), ("run", "box-a")):
                suffix = ("--", "true") if args[0] == "run" else ()
                result = self.command(*args, "--lock-timeout", "1", *suffix)
                self.assertEqual(result.code, 75, result.stderr)
                self.assertIn(b"Box lock not acquired within 1 s", result.stderr)
        finally:
            release.touch()
        self.command("wait", "box-a", job).check()

    def test_exec_streams_output_before_completion(self) -> None:
        tree = self.prepare_tree()
        output = self.root / "stream.log"
        command, release = self.held_command("stream", "echo early", "echo late")
        argv = [sys.executable, str(remote_workflow.ROOT / "bin/rbox"),
                "exec", "box-a", str(tree), "--", *command]
        with output.open("wb") as stream, subprocess.Popen(
                argv, env=self.environment, stdout=stream, stderr=subprocess.STDOUT) as process:
            try:
                self.waitfor(lambda: b"early\n" in output.read_bytes())
                self.assertIn(b"early\n", output.read_bytes())
                self.assertIsNone(process.poll())
                self.assertNotIn(b"late\n", output.read_bytes())
            finally:
                release.touch()
            self.assertEqual(process.wait(timeout=120), 0, output.read_text())
        self.assertIn(b"late\n", output.read_bytes())


if __name__ == "__main__":
    unittest.main()
