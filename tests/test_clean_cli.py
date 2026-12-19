# Clean CLI routing, validation and parallel list disk probe formatting.
# Uses fixture peers and mocked transport; depends only on unittest/stdlib.
import contextlib
import io
import threading
import unittest
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch

from rbox import clean, cli, config, fleet, jobs, pick, runner
from rbox.config import Box
from rbox.remote import Remote
from rbox.resolver import Peer
import test_core


class CleanCliTests(unittest.TestCase):
    box: Box
    peers: list[Peer]
    setUp = test_core.CoreTests.setUp

    def test_defaults_flags_and_output(self) -> None:
        with patch.object(Remote, "execute", return_value=runner.Result(0, b"report\n")) as execute, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["clean", "box-a"]), 0)
        self.assertEqual(output.getvalue(), "report\n")
        command = execute.call_args.kwargs["data"].decode()
        self.assertIn("level=safe", command)
        self.assertIn("max_age=86400", command)
        self.assertIn("flock -w 60 9", command)
        self.assertEqual(execute.call_args.kwargs["timeout"], 60 + clean.CLEAN_TIMEOUT)
        with patch.object(clean, "run", return_value=0) as run:
            self.assertEqual(cli.main(["clean", "box-a", "--level", "cache", "--older-than", "2d",
                                       "--dry-run", "--all-targets", "--orphans", "--lock-timeout", "4",
                                       "--repo", "demo"]), 0)
        self.assertEqual(run.call_args.kwargs, {"level": "cache", "older_than": "2d",
                                               "dry_run": True, "all_targets": True, "orphans": True,
                                               "lock_timeout": 4,
                                               "repo": "demo", "targets": [], "expired": False})
        with patch.object(clean, "run", return_value=0) as run:
            self.assertEqual(cli.main(["clean", "box-a", "--level", "target", "--all-targets"]), 0)
        self.assertEqual(run.call_args.kwargs["level"], "target")
        self.assertTrue(run.call_args.kwargs["all_targets"])
        with patch.object(Remote, "execute", return_value=runner.Result(0)) as execute:
            self.assertEqual(cli.main(["clean", "box-a", "--target", "a b", "--target", "c"]), 0)
        command = execute.call_args.kwargs["data"].decode()
        self.assertIn("level=cache", command)
        self.assertRegex(command, r"named_targets=\(\S*a b\S* c\)")

    def test_target_script_requires_scope_and_always_locks(self) -> None:
        with self.assertRaisesRegex(ValueError, "--level target requires --repo or --all-targets"):
            clean.script("box-a", level="target")
        with self.assertRaisesRegex(ValueError, "--all-targets requires --level cache or --level target"):
            clean.script("box-a", all_targets=True)
        generated = clean.script("box-a", level="target", repo="demo", already_locked=True)
        self.assertIn("level=target", generated)
        self.assertIn("repo_scope=demo", generated)
        self.assertIn("already_locked=0", generated)
        self.assertIn("flock -w 60 9", generated)
        generated = clean.script("box-a", level="target", all_targets=True)
        self.assertIn("level=target", generated)
        self.assertIn("all_targets=1", generated)
        self.assertIn("flock -w 60 9", generated)

    def test_invalid_options_never_contact_remote(self) -> None:
        for options in (["--older-than", "7"], ["--older-than", "-1d"], ["--older-than", "1.5d"],
                        ["--all-targets"], ["--orphans"], ["--lock-timeout", "nan"], ["--lock-timeout", "-1"],
                        ["--target", ""], ["--target", "a/b"], ["--target", ".."], ["--target", "a..b"],
                        ["--target", "."], ["--target", "a\nb"], ["--target", "ok", "--target", "../x"],
                        ["--level", "cache", "--target", "ok", "--orphans"]):
            with self.subTest(options=options), patch.object(Remote, "execute") as execute, \
                    contextlib.redirect_stderr(io.StringIO()):
                try:
                    self.assertNotEqual(cli.main(["clean", "box-a", *options]), 0)
                except SystemExit as error:
                    self.assertEqual(error.code, 2)
            execute.assert_not_called()

    def test_lock_failure_returns_75(self) -> None:
        failure = runner.Result(75, stderr=b"Box lock not acquired within 60 s\n")
        with patch.object(Remote, "execute", return_value=failure), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["clean", "box-a"]), 75)

    def test_worker_records_pid_and_physical_working_directory(self) -> None:
        script = jobs.worker("a" * 32, "~/tree", ["true"])
        self.assertIn('printf \'%s\\n\' "$$" > "$job/pid.tmp"', script)
        self.assertIn('mv "$job/pid.tmp" "$job/pid"', script)
        self.assertIn('pwd -P > "$job/directory"', script)
        self.assertLess(script.index("cd --"), script.index("pwd -P"))

    def test_list_free_column_and_failure_placeholder(self) -> None:
        answered = fleet.BoxStatus("box-a", online=True, free_gib=35.2, probe="ok")
        cases = ((answered, "-", "35.2GiB - - 0s - 0"),
                 (replace(answered, free_gib=None, probe="timeout"), "timeout", "? ? ? ? ? ?"))
        for sample, state, available in cases:
            with patch.object(cli, "status", return_value=self.peers), patch.object(
                    fleet, "collect", return_value=[sample]), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["list"]), 0)
            lines = output.getvalue().splitlines()
            self.assertEqual(lines[0], "BOX DNS IP ONLINE STATE FREE HOLDER REPO AGE IDLE WAITING PROBE_AGE")
            self.assertEqual(lines[1], f"box-a box-a-1.example.ts.net 100.64.0.2 true {state} {available} ?")

    def test_list_state_column_carries_the_probe_outcome_per_box(self) -> None:
        barrier = threading.Barrier(2, timeout=2)

        def probe(box: Box, peer: Peer, timeout: float, reset: bool) -> fleet.BoxStatus:
            if timeout == fleet.PROBE_TIMEOUT:
                barrier.wait()
            if box.name == "box-a":
                raise runner.CommandTimeout("ssh", 10, runner.Result(-9))
            return fleet.BoxStatus(box.name, online=True, free_gib=35.2, probe="ok")

        config.config_path().write_text('[[box]]\nname="box-a"\n[[box]]\nname="box-b"\n')
        with patch.object(cli, "status", return_value=self.peers), patch.object(
                fleet, "probe", side_effect=probe), \
                patch.object(fleet.time, "time", return_value=100), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["list"]), 0)
        lines = output.getvalue().splitlines()[1:]
        self.assertEqual(lines[0], "box-a box-a-1.example.ts.net 100.64.0.2 true timeout ? ? ? ? ? ? 0.0s")
        self.assertEqual(lines[1], "box-b box-b.example.ts.net 100.64.0.3 true - 35.2GiB - - 0s - 0 ?")

    def test_disk_probe_uses_home_ten_seconds_and_validates_response(self) -> None:
        response = (b'36700160\n1\n0.5\n4\nstamp\n{"holder":"aaaa", "repo":"demo",'
                    b' "age":42, "waiting":2, "warm_repos":[], "jobs_running":1}\n{}\n0\n')
        with patch.object(Remote, "execute", return_value=runner.Result(0, response)) as execute:
            self.assertEqual(cli.free_column(fleet.probe(self.box, self.peers[0])),
                             "35.0GiB aaaa demo 42s unknown 2")
        self.assertEqual(execute.call_args_list[0].kwargs["timeout"], 10)
        self.assertIn('rbox_disk "$HOME"', execute.call_args_list[0].args[0])
        for output in (b"", b"-1", b"nan", b"1\n2"):
            with patch.object(Remote, "execute", return_value=runner.Result(0, output)):
                with self.assertRaises(ValueError):
                    fleet.probe(self.box, self.peers[0])
