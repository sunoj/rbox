# Full-bundle retry regressions with synthetic Git results and remote transport.
# Uses unittest fixtures and mocks; never contacts a box or starts a job.
import contextlib
import io
import unittest
from pathlib import Path
from unittest.mock import patch

import test_core
from rbox import cli, jobs, runner, submodules, transfer
from rbox.remote import Remote

MISSING = b"error: Repository lacks these prerequisite commits:\nerror: " + b"b" * 40 + b"\n"


class SyncRetryTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def git(self, argv: list[str], *, cwd: Path, **_: object) -> runner.Result:
        if argv[1:3] == ["merge-base", "--is-ancestor"]:
            return runner.Result(1)
        answers = {"--show-toplevel": str(cwd).encode(), "HEAD": b"a" * 40,
                   "--git-common-dir": b".git", "shallow": b".git/shallow"}
        return runner.Result(0, answers.get(argv[-1], b""))

    def pipeline(self, commands: list[list[str]], *, output: Path, **_: object) -> runner.Result:
        output.write_bytes(b"fixture")
        return runner.Result(0)

    def prepare_submodules(self, remote: Remote, directory: Path, destination: str,
                           payload: Path, *, full: bool) -> None:
        target = payload / "sub/0"
        target.mkdir(parents=True)
        (target / "checkout.bundle").write_bytes(b"full" if full else b"incremental")
        (payload / "submodules").write_bytes(b"fixture")

    def invoke(self, responses: list[runner.Result], *, full: bool = False,
               action: str = "sync") -> tuple[int, str, list[str], int]:
        arguments = [action, "box-a", str(self.root), "--to", "~/tree"]
        arguments += ["--full"] if full else []
        arguments += ["--", "true"] if action == "exec" else []
        output = io.StringIO()
        with patch.object(transfer, "require", return_value="stamp"), \
                patch.object(runner, "run", side_effect=self.git), patch.object(
                runner, "pipeline", side_effect=self.pipeline) as pipeline, patch.object(
                submodules, "warn_uninitialized"), patch.object(
                submodules, "prepare", side_effect=self.prepare_submodules) as prepare, patch.object(
                Remote, "execute", return_value=runner.Result(0, b"b" * 40)), patch.object(
                Remote, "transfer", side_effect=responses) as send, patch.object(
                jobs, "start") as start, contextlib.redirect_stderr(output), contextlib.redirect_stdout(
                io.StringIO()):
            code = cli.main(arguments)
        start.assert_not_called()
        revisions = [call.args[0][0][-1] for call in pipeline.call_args_list
                     if call.args[0][0][:3] == ["git", "bundle", "create"]]
        self.assertEqual([call.kwargs["full"] for call in prepare.call_args_list],
                         [full] + ([True] if send.call_count == 2 else []))
        return code, output.getvalue(), revisions, send.call_count

    def test_missing_prerequisites_retry_once_with_full_bundle(self) -> None:
        code, output, revisions, attempts = self.invoke([runner.Result(1, stderr=MISSING), runner.Result(0)])
        self.assertEqual(code, 0)
        self.assertEqual(attempts, 2)
        self.assertEqual(revisions, ["b" * 40 + "..HEAD", "HEAD"])
        self.assertEqual(output.count("retrying once with full bundle"), 1)

    def test_second_failure_is_nonzero_and_exec_never_starts_a_job(self) -> None:
        code, output, revisions, attempts = self.invoke([
            runner.Result(1, stderr=MISSING), runner.Result(1, stderr=b"full fetch failed")], action="exec")
        self.assertEqual(code, 1)
        self.assertEqual(attempts, 2)
        self.assertEqual(revisions, ["b" * 40 + "..HEAD", "HEAD"])
        self.assertIn("full fetch failed", output)
        self.assertIn("sync to ~/tree", output)
        self.assertEqual(output.count("retrying once with full bundle"), 1)

    def test_applicable_incremental_bundle_stays_incremental(self) -> None:
        code, output, revisions, attempts = self.invoke([runner.Result(0)])
        self.assertEqual((code, attempts, revisions), (0, 1, ["b" * 40 + "..HEAD"]))
        self.assertNotIn("retrying", output)

    def test_explicit_full_failure_is_not_retried(self) -> None:
        code, output, revisions, attempts = self.invoke([runner.Result(1, stderr=MISSING)], full=True)
        self.assertEqual((code, attempts, revisions), (1, 1, ["HEAD"]))
        self.assertIn("lacks these prerequisite commits", output)
        self.assertNotIn("retrying", output)

    def test_repeated_missing_prerequisites_stop_after_full_retry(self) -> None:
        code, output, revisions, attempts = self.invoke([runner.Result(1, stderr=MISSING)] * 2)
        self.assertEqual((code, attempts, revisions), (1, 2, ["b" * 40 + "..HEAD", "HEAD"]))
        self.assertIn("lacks these prerequisite commits", output)
        self.assertEqual(output.count("retrying once with full bundle"), 1)

    def test_unrelated_errors_are_not_retried(self) -> None:
        for result, expected in ((runner.Result(1, stderr=b"patch failed"), 1),
                                 (runner.Result(69, stderr=b"disk refused"), 69),
                                 (runner.Result(75, stderr=b"Box lock not acquired within 3600 s\n"), 75)):
            with self.subTest(code=expected):
                code, output, _, attempts = self.invoke([result])
                self.assertEqual((code, attempts), (expected, 1))
                self.assertNotIn("retrying", output)

    def test_unavailable_target_commit_retries_with_full_bundle(self) -> None:
        for missing in (b"fatal: reference is not a tree: " + b"a" * 40 + b"\n",
                        b"fatal: unable to read tree (" + b"a" * 40 + b")\n"):
            with self.subTest(diagnostic=missing):
                code, output, revisions, attempts = self.invoke([
                    runner.Result(128, stderr=missing), runner.Result(0)])
                self.assertEqual((code, attempts, revisions), (0, 2, ["b" * 40 + "..HEAD", "HEAD"]))
                self.assertIn("target commit", output)
