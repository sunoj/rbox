# Job, transfer and CLI boundary regression tests without remote execution.
# Uses unittest, synthetic archives, and substituted subprocess services.
import contextlib
import io
import tarfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import cli, jobs, runner, transfer
from rbox.remote import Remote
import test_core

JOB = "a" * 32

class WorkTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        mock = patch("rbox.submodules.warn_uninitialized")
        mock.start()
        self.addCleanup(mock.stop)
        precondition = patch.object(transfer, "require", return_value="stamp")
        precondition.start()
        self.addCleanup(precondition.stop)

    def test_run_options_after_box_preserve_command_arguments(self) -> None:
        with patch("rbox.cli.jobs.start", return_value=JOB) as start, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["run", "box-a", "--dir", "~/work tree", "--jobs", "2", "--", "printf", "%s", "a b"]), 0)
        self.assertEqual(start.call_args.args[1:], (["printf", "%s", "a b"], "~/work tree", 2))

    def test_run_checks_stamp_and_uses_lock_clean_env_and_rustup_path(self) -> None:
        remote = Remote(self.box)
        with patch("rbox.jobs.require", return_value="stamp"), patch("rbox.jobs.uuid.uuid4") as identifier, patch.object(remote, "execute", return_value=runner.Result(0, JOB.encode())) as execute:
            identifier.return_value.hex = JOB
            self.assertEqual(jobs.start(remote, ["rustc", "--version"]), JOB)
        script = execute.call_args.kwargs["data"].decode()
        test_core.job_lock_end(self, script, 3600)
        for required in ("env -i",
                         "$HOME/.cargo/bin:$HOME/.foundry/bin:$HOME/.rbox/tools/node/bin:/usr/local/sbin:",
                         "CARGO_BUILD_JOBS=4", "CARGO_TERM_COLOR=never", "USER=builder",
                         "LOGNAME=builder", "nohup", "disown", ".rbox/stamp"):
            self.assertIn(required, script)
        self.assertIn(f'TMPDIR="$HOME/.rbox/jobs/{JOB}"/tmp', script)
        self.assertIn(f'mkdir "$HOME/.rbox/jobs/{JOB}" "$HOME/.rbox/jobs/{JOB}"/tmp', script)

    def test_worker_records_failure_even_when_chdir_fails(self) -> None:
        script = jobs.worker(JOB, "~/missing directory", ["false"])
        self.assertLess(script.index("trap "), script.index("cd --"))
        self.assertIn("exit.tmp", script)
        self.assertIn("mv ", script)

    def test_run_refuses_invalid_inputs_before_contact(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute") as execute:
            for command, count in (([], 1), (["true"], 0)):
                with self.assertRaises(ValueError):
                    jobs.start(remote, command, jobs=count)
        execute.assert_not_called()

    def test_wait_returns_actual_nonzero_exit(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", return_value=runner.Result(0, b"17\n")):
            self.assertEqual(jobs.wait(remote, JOB), 17)

    def test_wait_polls_and_respects_deadline(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", return_value=runner.Result(0)) as execute, patch("rbox.jobs.time.monotonic", side_effect=[0, 0, 0.5, 2]), patch("rbox.jobs.time.sleep"), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(jobs.wait(remote, JOB, 1), 124)
        self.assertEqual(execute.call_args.kwargs["timeout"], 1)

    def test_invalid_jobs_and_timeouts_are_rejected(self) -> None:
        for value in ("../stamp", "x", "$(id)"):
            with self.assertRaises(ValueError):
                jobs.job_path(value)
        for timeout in (0, -1, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                jobs.wait(Remote(self.box), JOB, timeout)

    def test_log_tail_and_missing_job_errors(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", return_value=runner.Result(0, b"rustc synthetic\n")) as execute, contextlib.redirect_stdout(io.StringIO()) as output:
            jobs.log(remote, JOB, 2)
        self.assertIn("tail -n 2", execute.call_args.args[0])
        self.assertEqual(output.getvalue(), "rustc synthetic\n")
        with patch.object(remote, "execute", return_value=runner.Result(1, stderr=b"Unknown job")):
            with self.assertRaisesRegex(RuntimeError, "Unknown job"):
                jobs.wait(remote, JOB)

    def test_sync_default_destination_is_per_local_worktree(self) -> None:
        # Regression: worktrees at one HEAD once shared ~/.rbox/work/<repo>/<head> and mixed edits.
        def git(argv: list[str], cwd: Path, **_: object) -> runner.Result:
            answers = {"--show-toplevel": str(cwd).encode(), "HEAD": b"a" * 40,
                       "--git-common-dir": str(self.root / "main/.git").encode()}
            return runner.Result(0, answers.get(argv[-1], b""))
        destinations = []
        for name in ("one", "two", "one"):
            local = self.root / name
            local.mkdir(exist_ok=True)
            with patch.object(runner, "run", side_effect=git), patch.object(runner, "pipeline"), patch(
                    "rbox.submodules.prepare"), patch.object(transfer, "prepare_bundle"), patch.object(
                    transfer, "send_payload") as send:
                destinations.append(transfer.sync(Remote(self.box), str(local)))
            self.assertEqual(send.call_args.args[1], destinations[-1])
        self.assertRegex(destinations[0], r"^~/\.rbox/work/main/a{40}-[0-9a-f]{12}$")
        self.assertNotEqual(destinations[0], destinations[1])
        self.assertEqual(destinations[0], destinations[2])

    def test_sync_streams_bundle_and_separate_index_and_worktree_patches(self) -> None:
        remote = Remote(self.box)
        results = [runner.Result(0, str(self.root).encode()), runner.Result(0, b"a" * 40),
                   runner.Result(0, b".git\n"), runner.Result(0), runner.Result(0), runner.Result(0), runner.Result(0, b".git/shallow")]
        with patch.object(runner, "run", side_effect=results), patch.object(remote, "execute", return_value=runner.Result(0)), patch.object(remote, "transfer", return_value=runner.Result(0)) as copy, patch.object(runner, "pipeline", side_effect=self.write_pipeline) as pipeline, contextlib.redirect_stderr(io.StringIO()):
            transfer.sync(remote, str(self.root), "~/space dir")
        self.assertEqual(pipeline.call_args_list[0].args[0], [["git", "bundle", "create", "-", "HEAD"]])
        self.assertIn("--cached", pipeline.call_args_list[1].args[0][0])
        self.assertNotIn("--cached", pipeline.call_args_list[2].args[0][0])
        self.assertIn("--diff-filter=A", pipeline.call_args_list[3].args[0][0])
        self.assertIn("--diff-filter=D", pipeline.call_args_list[4].args[0][0])
        self.assertIn("checkout.bundle", copy.call_args.kwargs["producers"][0])
        self.assertIn("checkout -q --detach --force", copy.call_args.kwargs["data"][16:].decode())
        test_core.job_lock_end(self, copy.call_args.kwargs["data"][16:].decode(), 3600)
        self.assertEqual(copy.call_args.kwargs["timeout"], transfer.SYNC_TIMEOUT + jobs.LOCK_TIMEOUT)

    def test_cleanup_preserves_target_and_restores_deleted_intent_before_patch(self) -> None:
        script = transfer.checkout("~/tree", "a" * 40)
        self.assertLess(script.index("checkout -q --detach --force"), script.index("git clean -qfdx -e target/"))
        self.assertLess(script.index("git clean"), script.index('"$payload/index.patch"'))
        self.assertIn('git --literal-pathspecs add --intent-to-add -- "$path"', script)
        self.assertLess(script.index('done < "$payload/deleted"'), script.index('"$payload/work.patch"'))

    def test_checkout_touches_tracked_files_after_materializing(self) -> None:
        script = transfer.checkout("~/tree", "a" * 40)
        touch = "git ls-files -z | xargs -0 -r touch -c --"
        self.assertIn(touch, script)
        self.assertLess(script.index('"$payload/work.patch"'), script.index(touch))
        self.assertLess(script.index('tar -xf "$payload/untracked.tar"'), script.index(touch))
        self.assertLess(script.index('test "$(git rev-parse HEAD)"'), script.index(touch))

    def write_pipeline(self, commands: list[list[str]], *, output: Path, **options: object) -> runner.Result:
        output.write_bytes(b"fixture")
        return runner.Result(0)

    def test_sync_rejects_tracked_target_before_sending(self) -> None:
        remote = Remote(self.box)
        results = [runner.Result(0, str(self.root).encode()), runner.Result(0, b"a" * 40),
                   runner.Result(0, b".git\n"), runner.Result(0, b"target/build-output\n")]
        with patch.object(runner, "run", side_effect=results), patch.object(remote, "transfer") as copy:
            with self.assertRaisesRegex(ValueError, "tracked target/"):
                transfer.sync(remote, str(self.root))
        copy.assert_not_called()

    def test_sync_aborts_before_transfer_when_bundle_fails(self) -> None:
        remote = Remote(self.box)
        results = [runner.Result(0, str(self.root).encode()), runner.Result(0, b"a" * 40),
                   runner.Result(0, b".git\n"), runner.Result(0), runner.Result(0), runner.Result(0)]
        with patch.object(runner, "run", side_effect=results), patch.object(remote, "execute", return_value=runner.Result(0)), patch.object(
            runner, "pipeline", return_value=runner.Result(2, stderr=b"bundle failed")
        ), patch.object(remote, "transfer") as copy:
            with self.assertRaisesRegex(RuntimeError, "bundle failed"):
                transfer.sync(remote, str(self.root))
        copy.assert_not_called()

    def archive(self, name: str, kind: bytes = tarfile.REGTYPE) -> Path:
        archive = self.root / "test.tar.gz"
        with tarfile.open(archive, "w:gz") as stream:
            member = tarfile.TarInfo(name)
            member.type = kind
            member.size = 0
            stream.addfile(member)
        return archive

    def test_fetch_extracts_regular_file_to_exact_destination(self) -> None:
        archive = self.archive("artifact")
        destination = self.root / "renamed"
        transfer.extract(archive, destination)
        self.assertTrue(destination.is_file())

    def test_fetch_rejects_escape_and_special_files(self) -> None:
        for name, kind in (("../escape", tarfile.REGTYPE),
                           ("/absolute", tarfile.REGTYPE),
                           ("link", tarfile.SYMTYPE), ("device", tarfile.CHRTYPE)):
            archive = self.archive(name, kind)
            with self.assertRaises(ValueError):
                transfer.extract(archive, self.root / "destination")

    def test_fetch_refuses_existing_destination_before_remote_contact(self) -> None:
        destination = self.root / "file"
        destination.write_bytes(b"old")
        with patch.object(Remote, "transfer") as copy:
            with self.assertRaisesRegex(ValueError, "already exists"):
                transfer.fetch(Remote(self.box), "~/file", str(destination))
        copy.assert_not_called()

    def test_sync_does_not_ignore_pipeline_failure(self) -> None:
        remote = Remote(self.box)
        results = [runner.Result(0, str(self.root).encode()), runner.Result(0, b"a" * 40),
                   runner.Result(0, b".git\n"), runner.Result(0), runner.Result(0), runner.Result(0), runner.Result(0, b".git/shallow")]
        with patch.object(runner, "run", side_effect=results), patch.object(remote, "execute", return_value=runner.Result(0)), patch.object(runner, "pipeline", return_value=runner.Result(0)), patch.object(remote, "transfer", return_value=runner.Result(2, stderr=b"tracked file missing")), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "tracked file missing"):
                transfer.sync(remote, str(self.root))

    def test_same_head_sends_no_bundle_or_boundary(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", return_value=runner.Result(0, b"a" * 40)), patch.object(runner, "run") as run, patch.object(runner, "pipeline") as pipeline:
            transfer.prepare_bundle(remote, self.root, "~/tree", "a" * 40, self.root)
        run.assert_not_called()
        pipeline.assert_not_called()
        self.assertFalse((self.root / "checkout.bundle").exists())
        self.assertFalse((self.root / "shallow").exists())

    def test_known_remote_head_bundles_only_missing_commits(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", return_value=runner.Result(0, b"b" * 40)) as probe, patch.object(runner, "run", side_effect=[runner.Result(0), runner.Result(1)]) as run, patch.object(runner, "pipeline", side_effect=self.write_pipeline) as pipeline:
            transfer.prepare_bundle(remote, self.root, "~/space dir", "a" * 40, self.root)
        self.assertIn("git -C", probe.call_args.args[0])
        self.assertEqual(run.call_args_list[0].args[0], ["git", "cat-file", "-e", "b" * 40 + "^{commit}"])
        self.assertEqual(run.call_args_list[1].args[0], ["git", "merge-base", "--is-ancestor", "HEAD", "b" * 40])
        self.assertEqual(pipeline.call_args.args[0], [["git", "bundle", "create", "-", "b" * 40 + "..HEAD"]])
        self.assertFalse((self.root / "shallow").exists())

    def test_missing_or_unknown_remote_head_uses_temporary_depth_one_clone(self) -> None:
        for previous in (b"", b"b" * 40):
            remote = Remote(self.box)
            results = ([runner.Result(1)] if previous else []) + [runner.Result(0)]
            with self.subTest(previous=previous), patch.object(remote, "execute", return_value=runner.Result(0, previous)), patch.object(runner, "run", side_effect=results) as run, patch.object(transfer, "initial_bundle") as initial:
                transfer.prepare_bundle(remote, self.root, "~/tree", "a" * 40, self.root)
            clone = run.call_args.args[0]
            self.assertEqual(clone[:5], ["git", "clone", "--depth", "1", "--no-checkout"])
            self.assertEqual(clone[5], self.root.as_uri())
            self.assertEqual(initial.call_args.args[0], Path(clone[6]))

    def test_rewound_head_sends_no_bundle_or_boundary(self) -> None:
        remote = Remote(self.box)
        results = [runner.Result(0), runner.Result(0)]
        with patch.object(remote, "execute", return_value=runner.Result(0, b"b" * 40)), patch.object(
            runner, "run", side_effect=results
        ) as run, patch.object(runner, "pipeline") as pipeline:
            transfer.prepare_bundle(remote, self.root, "~/tree", "a" * 40, self.root)
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["git", "cat-file", "-e", "b" * 40 + "^{commit}"],
            ["git", "merge-base", "--is-ancestor", "HEAD", "b" * 40],
        ])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["cwd"], self.root)
        pipeline.assert_not_called()
        self.assertFalse((self.root / "checkout.bundle").exists())
        self.assertFalse((self.root / "shallow").exists())

    def test_full_explicitly_sends_available_history_even_for_same_head(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", return_value=runner.Result(0, b"a" * 40)), patch.object(transfer, "initial_bundle") as initial:
            transfer.prepare_bundle(remote, self.root, "~/tree", "a" * 40, self.root, full=True)
        initial.assert_called_once_with(self.root, self.root)
        with patch("rbox.cli.transfer.sync", return_value="~/tree") as sync, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["sync", "box-a", str(self.root), "--full"]), 0)
        self.assertTrue(sync.call_args.kwargs["full"])

    def test_transfer_timeout_reports_bundle_bytes_and_destination(self) -> None:
        (self.root / "checkout.bundle").write_bytes(b"1234567")
        remote = Remote(self.box)
        with patch.object(remote, "transfer", side_effect=RuntimeError("Pipeline timed out after 5400s")), contextlib.redirect_stderr(io.StringIO()) as output:
            with self.assertRaisesRegex(RuntimeError, r"~/space dir \(bundle 7 bytes\).*timed out"):
                transfer.send_payload(remote, "~/space dir", "a" * 40, self.root)
        self.assertIn("bundle 7 bytes", output.getvalue())

    def test_patch_only_payload_does_not_include_bundle(self) -> None:
        (self.root / "work.patch").write_bytes(b"patch")
        remote = Remote(self.box)
        with patch.object(remote, "transfer", return_value=runner.Result(0)) as copy, contextlib.redirect_stderr(io.StringIO()) as output:
            transfer.send_payload(remote, "~/tree", "a" * 40, self.root)
        self.assertNotIn("checkout.bundle", copy.call_args.kwargs["producers"][0])
        self.assertIn("bundle 0 bytes (no bundle)", output.getvalue())

    def test_send_payload_touches_sources_with_and_without_bundle(self) -> None:
        remote = Remote(self.box)
        bundle = self.root / "checkout.bundle"
        touch = "git ls-files -z | xargs -0 -r touch -c --"
        for present in (True, False):
            if present:
                bundle.write_bytes(b"bundle")
            elif bundle.exists():
                bundle.unlink()
            with self.subTest(bundle=present), patch.object(
                remote, "transfer", return_value=runner.Result(0)
            ) as copy, contextlib.redirect_stderr(io.StringIO()) as output:
                transfer.send_payload(remote, "~/tree", "a" * 40, self.root)
            self.assertIn(touch, copy.call_args.kwargs["data"][16:].decode())
            names = copy.call_args.kwargs["producers"][0]
            if present:
                self.assertIn("checkout.bundle", names)
            else:
                self.assertNotIn("checkout.bundle", names)
                self.assertIn("bundle 0 bytes (no bundle)", output.getvalue())

    def test_run_refuses_mismatched_stamp_before_launch(self) -> None:
        remote = Remote(self.box)
        with patch("rbox.jobs.require", side_effect=RuntimeError("ensure first")), patch.object(remote, "execute") as execute:
            with self.assertRaisesRegex(RuntimeError, "ensure first"):
                jobs.start(remote, ["true"])
        execute.assert_not_called()
