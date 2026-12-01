# Exec orchestration, lock errors and incremental log regression tests.
# Uses fixture configuration and mocked Remote calls; no local E2E execution.
import contextlib
import io
import shlex
import unittest
from unittest.mock import patch

from rbox import cli, jobs, runner, scheduling, transfer
from rbox.remote import Remote
import test_core

JOB = "a" * 32


class ExecTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_exec_syncs_then_starts_then_streams_and_returns_job_code(self) -> None:
        with patch.object(transfer, "sync", return_value="~/caller") as sync, patch.object(jobs, "start", return_value=JOB) as start, patch.object(jobs, "follow", return_value=7) as follow, contextlib.redirect_stderr(io.StringIO()) as output:
            code = cli.main(["exec", "box-a", str(self.root), "--to", "~/caller", "--jobs", "2",
                             "--lock-timeout", "9", "--timeout", "5", "--env", "A=a b",
                             "--env", "B=two", "--", "printf", "%s", "a b"])
        self.assertEqual(code, 7)
        self.assertEqual(sync.call_args.args[1:], (str(self.root), "~/caller"))
        self.assertEqual(sync.call_args.kwargs, {"lock_timeout": 9, "untracked": False,
                                                 "command": ["printf", "%s", "a b"],
                                                 "env": ["A=a b", "B=two"]})
        self.assertEqual(start.call_args.args[1:], (["printf", "%s", "a b"], "~/caller", 2))
        self.assertEqual(start.call_args.kwargs, {"env": ["A=a b", "B=two"], "lock_timeout": 9,
                                         "repo": scheduling.repo_key(str(self.root)), "cache_ttl": None})
        self.assertEqual(follow.call_args.args[1:], (JOB, 5))
        self.assertIn(JOB, output.getvalue())

    def test_run_and_exec_touch_checkout_sources_inside_locked_job_before_command(self) -> None:
        touch = "git ls-files -z | xargs -0 -r touch -c --"
        for action in ("run", "exec"):
            arguments = (["--dir", "~/tree", "--repo", "demo"] if action == "run"
                         else [str(self.root), "--to", "~/tree"])
            with self.subTest(action=action), patch.object(
                transfer, "sync", return_value="~/tree"
            ), patch.object(jobs, "require", return_value="stamp"), patch.object(
                jobs.uuid, "uuid4"
            ) as identifier, patch.object(jobs, "follow", return_value=0), patch.object(
                scheduling, "repo_key", return_value="demo"
            ), patch.object(Remote, "prepare", return_value=["ssh", "builder@box-a"]), patch.object(
                runner, "run", return_value=runner.Result(0, JOB.encode())
            ) as run, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                identifier.return_value.hex = JOB
                self.assertEqual(cli.main([action, "box-a", *arguments, "--", "cargo", "test", "--locked"]), 0)
            run.assert_called_once()
            launch = run.call_args.kwargs["data"].decode()
            worker = launch.split("/worker.sh <<", 1)[1].split("\n", 1)[1].split("\nRBOX_", 1)[0]
            self.assertIn('CARGO_TARGET_DIR="$HOME"/.rbox/target/demo', launch)
            self.assertLess(test_core.job_lock_end(self, launch, 3600), launch.index("nohup env -i"))
            self.assertNotIn(touch, launch.replace(worker, "")[:launch.index("nohup env -i")])
            self.assertIn("if source_root=$(git rev-parse --show-toplevel 2>/dev/null); then", worker)
            self.assertLess(worker.index('cd -- "$HOME"/tree'), worker.index(touch))
            self.assertIn('(cd -- "$source_root" && ' + touch + ")", worker)
            self.assertLess(worker.index(touch), worker.index("cargo test --locked"))

    def test_invalid_exec_inputs_never_sync(self) -> None:
        for options in ([], ["--env", "lower=x", "--", "true"], ["--jobs", "0", "--", "true"],
                        ["--timeout", "nan", "--", "true"], ["--lock-timeout", "-1", "--", "true"]):
            with self.subTest(options=options), patch.object(transfer, "sync") as sync, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["exec", "box-a", str(self.root), *options]), 1)
            sync.assert_not_called()

    def test_environment_is_validated_and_quoted_literally(self) -> None:
        for assignment in ("a=1", "1A=1", "A-B=1", "A", "A=\0"):
            with self.assertRaises(ValueError):
                jobs.validate_run(["true"], 1, [assignment], 1)
        values = ["_A=", "CARGO_TARGET_DIR=/home/builder/.rbox/target/demo", "A=a b'$(id);=x"]
        jobs.validate_run(["true"], 1, values, 0)
        script = jobs.worker(JOB, "~/tree", ["true"], values)
        self.assertIn("export " + shlex.join(values), script)
        self.assertLess(script.index("job="), script.index("export "))
        self.assertLess(script.index("exited with code"), script.index("exit.tmp"))

    def test_start_allows_lock_wait_in_transport_deadline(self) -> None:
        remote = Remote(self.box)
        with patch.object(jobs, "require", return_value="stamp"), patch.object(jobs.uuid, "uuid4") as identifier, patch.object(remote, "execute", return_value=runner.Result(0, JOB.encode())) as execute:
            identifier.return_value.hex = JOB
            jobs.start(remote, ["true"], lock_timeout=90, env=["A=one"])
        self.assertEqual(execute.call_args.kwargs["timeout"], 90 + runner.REMOTE_TIMEOUT)
        test_core.job_lock_end(self, execute.call_args.kwargs["data"].decode(), 90)
        self.assertIn("export A=one", execute.call_args.kwargs["data"].decode())

    def test_start_propagates_lock_timeout_but_other_errors_stay_errors(self) -> None:
        result = runner.Result(75, stderr=b"Box lock not acquired within 1 s\n")
        with patch.object(jobs, "require", return_value="stamp"), patch.object(Remote, "execute", return_value=result):
            with self.assertRaises(jobs.LockTimeout):
                jobs.start(Remote(self.box), ["true"], lock_timeout=1)
        with self.assertRaisesRegex(RuntimeError, "Command exited 75") as error:
            jobs.check_lock(runner.Result(75), 1)
        self.assertNotIsInstance(error.exception, jobs.LockTimeout)

    def test_lock_timeout_maps_to_75_for_sync_run_and_exec(self) -> None:
        for action, method in (("sync", "transfer.sync"), ("run", "jobs.start"), ("exec", "transfer.sync")):
            arguments = [action, "box-a"] + ([str(self.root)] if action != "run" else [])
            if action != "sync":
                arguments += ["--", "true"]
            with patch("rbox.cli." + method, side_effect=jobs.LockTimeout("Box lock not acquired within 1 s")), contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(cli.main(arguments), 75)
            self.assertIn("Box lock not acquired within 1 s", output.getvalue())

    def test_disk_refusal_maps_to_69_for_sync_run_and_exec(self) -> None:
        for action, method in (("sync", "transfer.sync"), ("run", "jobs.start"), ("exec", "transfer.sync")):
            arguments = [action, "box-a"] + ([str(self.root)] if action != "run" else [])
            if action != "sync":
                arguments += ["--", "true"]
            with patch("rbox.cli." + method, side_effect=jobs.DiskRefused("rbox: box-a 1.0 GiB free; requires 10 GiB")), contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(cli.main(arguments), 69)
            self.assertIn("rbox: box-a 1.0 GiB free; requires 10 GiB", output.getvalue())

    def test_sync_preserves_lock_error_even_when_producer_fails(self) -> None:
        remote = Remote(self.box)
        result = runner.Result(-13, stderr=b"producer failed\nBox lock not acquired within 1 s\n")
        with patch.object(remote, "transfer", return_value=result), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(jobs.LockTimeout):
                transfer.send_payload(remote, "~/tree", "a" * 40, self.root, 1)
        for timeout in (-1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                jobs.lock_script(timeout)

    def test_follow_reads_new_bytes_and_flushes_before_job_finishes(self) -> None:
        remote = Remote(self.box)
        chunks = [runner.Result(0, b"\nfirst\n\xe2"), runner.Result(0, b"\n\x82\xac\n"),
                  runner.Result(0, b"124\ntail\nrbox: job " + JOB.encode() + b" exited with code 124\n")]
        output = io.StringIO()
        with patch.object(remote, "execute", side_effect=chunks) as execute, patch.object(jobs.time, "sleep") as sleep, contextlib.redirect_stdout(output):
            sleep.side_effect = lambda _: self.assertTrue(output.getvalue().startswith("first\n"))
            self.assertEqual(jobs.follow(remote, JOB), 124)
        self.assertIn("first\n€\ntail\n", output.getvalue())
        for call, offset in zip(execute.call_args_list, (1, 8, 11)):
            self.assertIn(f"tail -c +{offset} ", call.args[0])
        self.assertEqual(sleep.call_count, 2)

    def test_follow_timeout_names_job_and_does_not_add_exit_line(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", return_value=runner.Result(0, b"\npartial\n")), patch.object(jobs.time, "monotonic", side_effect=[0, 0, 0, 5]), patch.object(jobs.time, "sleep"), contextlib.redirect_stderr(io.StringIO()) as error, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(jobs.follow(remote, JOB, 5), 124)
        self.assertEqual(output.getvalue(), "partial\n")
        self.assertIn(f"job {JOB} still running after 5 s; the job continues on the box", error.getvalue())

    def test_follow_transport_deadline_reports_wait_timeout(self) -> None:
        error = runner.CommandTimeout("ssh", 5, runner.Result(-9))
        with patch.object(Remote, "execute", side_effect=error), patch.object(jobs.time, "monotonic", side_effect=[0, 0, 5]), contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertEqual(jobs.follow(Remote(self.box), JOB, 5), 124)
        self.assertIn(JOB, output.getvalue())

    def test_follow_rejects_bad_status_and_wait_timeout_names_job(self) -> None:
        for response in (b"bad\n", b"256\n", b"0"):
            with patch.object(Remote, "execute", return_value=runner.Result(0, response)):
                with self.assertRaises(RuntimeError):
                    jobs.follow(Remote(self.box), JOB)
        with patch.object(jobs.time, "monotonic", side_effect=[0, 5]), contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertEqual(jobs.wait(Remote(self.box), JOB, 5), 124)
        self.assertIn(JOB, output.getvalue())

    def test_wait_retries_a_slow_poll_and_returns_the_job_code(self) -> None:
        slow = runner.CommandTimeout("ssh", 60, runner.Result(-9))
        with patch.object(Remote, "execute", side_effect=[slow, runner.Result(0, b""), runner.Result(0, b"3\n")]) as execute, patch.object(jobs.time, "sleep"):
            self.assertEqual(jobs.wait(Remote(self.box), JOB, 600), 3)
        self.assertEqual(execute.call_count, 3)
        self.assertLessEqual(execute.call_args.kwargs["timeout"], runner.POLL_TIMEOUT)

    def test_follow_retries_a_slow_poll_from_the_same_offset(self) -> None:
        slow = runner.CommandTimeout("ssh", 60, runner.Result(-9))
        chunks = [runner.Result(0, b"\nfirst\n"), slow, runner.Result(0, b"0\nlast\n")]
        with patch.object(Remote, "execute", side_effect=chunks) as execute, patch.object(jobs.time, "sleep"), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(jobs.follow(Remote(self.box), JOB, 600), 0)
        self.assertEqual(output.getvalue(), "first\nlast\n")
        self.assertIn("tail -c +7 ", execute.call_args_list[1].args[0])
        self.assertIn("tail -c +7 ", execute.call_args_list[2].args[0])
