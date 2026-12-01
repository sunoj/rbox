# Regressions for unbounded remote scripts and exact binary-payload framing.
# Substitutes transport and subprocess boundaries; only private fixture files are written locally.
import contextlib
import io
import os
import shlex
import unittest
from pathlib import Path
from typing import BinaryIO, cast
from unittest.mock import Mock, patch

from rbox import archives, clean, ensure, jobs, runner, transfer
from rbox.remote import Remote
import test_core
from shell_support import run_script

JOB = "a" * 32


class ShellStreamTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_fixture_script_file_preserves_large_source_and_binary_stdin(self) -> None:
        source = "# fixture\n" * 30000 + "cat\nexit 17\n"
        payload = b"\0binary\xffpayload\n"
        original_run = runner.run
        paths: list[Path] = []

        def launch(argv: list[str], **kwargs: object) -> runner.Result:
            self.assertTrue(all(len(argument) < 4096 for argument in argv))
            self.assertEqual(kwargs["data"], payload)
            path = Path(argv[-1])
            paths.append(path)
            self.assertEqual(path.read_text(), source)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            return original_run(argv, data=payload, env=dict(os.environ))

        with patch.object(runner, "run", side_effect=launch):
            result = run_script(source, options=('-eu',), data=payload, env=dict(os.environ))
        self.assertEqual((result.code, result.stdout), (17, payload))
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())

    def test_large_legacy_job_streams_script_and_launches_private_worker_file(self) -> None:
        argument = "x" * (300 * 1024)
        remote = Remote(self.box)
        with patch.object(jobs, "require", return_value="stamp"), \
                patch.object(jobs.uuid, "uuid4", return_value=Mock(hex=JOB)), \
                patch("rbox.job_records.remember_job"), \
                patch.object(remote, "execute", return_value=runner.Result(0, JOB.encode())) as execute:
            jobs.start(remote, ["fixture-command", argument], repo="demo")
        self.assertEqual(execute.call_args.args[0], "bash -s")
        source = execute.call_args.kwargs["data"].decode()
        self.assertIn(argument, source)
        self.assertIn("umask 077", source)
        self.assertIn(f'/bin/bash --noprofile --norc "$HOME/.rbox/jobs/{JOB}"/worker.sh', source)
        self.assertIn('cd -- "$HOME"', source)
        self.assertNotIn("/bin/bash --noprofile --norc -c", source)

    def test_loader_reads_large_script_without_consuming_binary_payload(self) -> None:
        from rbox import shell
        source = b"# fixture\n" + b"x" * (300 * 1024)
        payload = b"\0binary\xffpayload\n"
        command, frame = shell.framed(source)
        self.assertLess(len(command), 4096)
        incoming = io.BytesIO(frame + payload)
        paths: list[Path] = []

        def launch(argv: list[str]) -> int:
            self.assertEqual(argv[0], "/bin/bash")
            path = Path(argv[1])
            paths.append(path)
            self.assertEqual(path.read_bytes(), source)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.stat().st_uid, os.getuid())
            self.assertEqual(incoming.read(), payload)
            return 17

        with patch("os.read", side_effect=lambda fd, count: incoming.read(min(count, 113))), \
                patch("subprocess.call", side_effect=launch):
            with self.assertRaises(SystemExit) as caught:
                exec(shlex.split(command)[2], {})
        self.assertEqual(caught.exception.code, 17)
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())

    def test_pipeline_supplies_frame_to_producer_before_archive(self) -> None:
        from rbox import shell
        command, frame = shell.framed(b"fixture script\n")
        remote = Remote(self.box)
        captured: list[bytes] = []

        def spawn(argv: list[str], **kwargs: object) -> Mock:
            if not captured:
                captured.append(cast(BinaryIO, kwargs["stdin"]).read())
            return Mock(returncode=0)

        with patch.object(remote, "prepare", return_value=["fixture-transport"]), \
                patch.object(runner.subprocess, "Popen", side_effect=spawn):
            result = remote.transfer(command, data=frame, producers=[shell.producer(["tar", "-czf", "-"])])
        self.assertEqual(result.code, 0)
        self.assertEqual(captured, [frame])

    def test_sync_streams_large_checkout_script_before_archive(self) -> None:
        source = "# fixture\n" + "x" * (300 * 1024)
        remote = Remote(self.box)
        with patch.object(transfer, "checkout", return_value=source), \
                patch.object(remote, "transfer", return_value=runner.Result(0)) as send, \
                contextlib.redirect_stderr(io.StringIO()):
            transfer.send_payload(remote, "~/tree", "a" * 40, self.root, repo="demo")
        self.assertLess(len(send.call_args.args[0]), 4096)
        self.assertEqual(send.call_args.kwargs["data"][16:], source.encode())
        producer = send.call_args.kwargs["producers"][0]
        self.assertEqual(producer[:2], ["python3", "-c"])
        self.assertIn(archives.STREAM, producer)

    def test_clean_streams_unbounded_target_selection(self) -> None:
        remote = Remote(self.box)
        names = [f"target-{index}" for index in range(30000)]
        with patch.object(remote, "execute", return_value=runner.Result(0)) as execute:
            clean.run(remote, targets=names)
        self.assertEqual(execute.call_args.args[0], "bash -s")
        source = execute.call_args.kwargs["data"]
        self.assertGreater(len(source), 256 * 1024)
        self.assertIn(b"target-29999", source)

    def test_hiboss_ensure_streams_large_wrapper_before_payload(self) -> None:
        remote = Remote(self.box)
        source = b"# fixture\n" + b"x" * (300 * 1024)
        node = ensure.hiboss.Environment({"hiboss": b"fixture binary"})
        with patch.object(ensure, "stamp", return_value="stamp"), \
                patch.object(ensure.hiboss, "environment", return_value=node), \
                patch.object(ensure.hiboss, "payload", return_value=b"fixture archive"), \
                patch.object(ensure, "bootstrap", return_value=source), \
                patch.object(ensure, "prune_after_ensure"), patch.object(ensure, "run_after_ensure"), \
                patch.object(remote, "execute", side_effect=[runner.Result(0),
                             runner.Result(0, b"ensure complete\n")]) as execute, \
                contextlib.redirect_stdout(io.StringIO()):
            ensure.ensure(remote)
        self.assertLess(len(execute.call_args.args[0]), 4096)
        frame = execute.call_args.kwargs["data"]
        self.assertEqual(frame[16:16 + len(source)], source)
        self.assertEqual(frame[16 + len(source):], b"fixture archive")


if __name__ == "__main__":
    unittest.main()
