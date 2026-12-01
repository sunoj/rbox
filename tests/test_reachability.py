# Shared CLI reachability regressions with the Tailscale fixture and a fake runner.
# Exercises status, list and ensure without contacting a box or changing its configuration.
import contextlib
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from rbox import cli, ensure, fleet, reachability, runner
import test_core
import test_fleet


class ReachabilityTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    response = test_fleet.FleetTests.response

    def fake_run(self, argv: list[str], **kwargs: object) -> runner.Result:
        if argv[-1] == "--help":
            return runner.Result(0)
        if argv[:2] == ["tailscale", "status"]:
            raise AssertionError("Peer discovery must use the injected fixture")
        if "root@box-a-1.example.ts.net" in argv:
            return runner.Result(0, ensure.stamp(self.box).encode())
        self.assertIn("builder@box-a-1.example.ts.net", argv)
        return runner.Result(0, self.response())

    def test_stale_online_flag_cannot_veto_working_ssh_in_any_command(self) -> None:
        peers = [replace(self.peers[0], online=False)]
        with patch.object(cli, "status", return_value=peers), patch(
                "rbox.remote.status", return_value=peers), patch.object(
                runner, "run", side_effect=self.fake_run):
            for arguments in (["status", "--json"], ["list"], ["ensure", "box-a"]):
                with self.subTest(command=arguments[0]), contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main(arguments), 0)
                text = output.getvalue()
                if arguments[0] == "status":
                    sample = json.loads(text)["boxes"][0]
                    self.assertFalse(sample["online"])
                    self.assertEqual(sample["probe"], "ok")
                    self.assertEqual(sample["free_gib"], 35)
                elif arguments[0] == "list":
                    self.assertIn("false - 35.0GiB", text)
                else:
                    self.assertIn("already ensured", text)

    def test_truly_offline_peer_fails_once_within_ten_seconds_for_every_timeout(self) -> None:
        peers = [replace(self.peers[0], online=False)]
        for arguments in (["ensure", "box-a"], ["status", "--json"], ["ssh", "box-a"]):
            clock = [0.0]
            commands: list[list[str]] = []

            def run(argv: list[str], *, timeout: float, **kwargs: object) -> runner.Result:
                if argv[-1] == "--help":
                    clock[0] += 1
                    return runner.Result(0)
                commands.append(argv)
                clock[0] += timeout
                raise runner.CommandTimeout("ssh", timeout, runner.Result(-9))

            with self.subTest(command=arguments[0]), patch.object(cli, "status", return_value=peers), \
                    patch("rbox.remote.status", return_value=peers), patch(
                    "rbox.remote.time.monotonic", side_effect=lambda: clock[0]), patch.object(
                    runner, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()) as output, \
                    contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.main(arguments), 0 if arguments[0] == "status" else 1)
                self.assertLessEqual(clock[0], 10)
                self.assertEqual(len(commands), 1)
                self.assertIn("ConnectTimeout=5", commands[0])
                self.assertEqual(commands[0][-1].splitlines()[-1], "true")
                text = output.getvalue() if arguments[0] == "status" else errors.getvalue()
                self.assertIn("box-a: offline (tailnet-offline)", text)
                if arguments[0] == "status":
                    self.assertEqual(json.loads(text)["boxes"][0]["probe_step"], "tailnet-offline")

    def test_only_offline_hint_adds_one_quick_probe_before_the_requested_command(self) -> None:
        for online in (True, False):
            peers = [replace(self.peers[0], online=online)]
            with self.subTest(online=online), patch("rbox.remote.status", return_value=peers), \
                    patch.object(runner, "run", return_value=runner.Result(0)) as run:
                self.assertEqual(fleet.Remote(self.box).shell(["echo ready"]), 0)
            commands = [call for call in run.call_args_list if call.args[0][-1] != "--help"]
            self.assertEqual(len(commands), 1 if online else 2)
            self.assertEqual(commands[-1].args[0][-1], "echo ready")
            self.assertTrue(commands[-1].kwargs["interactive"])
            if not online:
                self.assertIn("ConnectTimeout=5", commands[0].args[0])
                self.assertLessEqual(commands[0].kwargs["timeout"], 10)

    def test_no_start_marker_never_claims_remote_command_execution(self) -> None:
        self.assertEqual(reachability.failing_step(RuntimeError("refused")), "tcp")
        self.assertEqual(reachability.failing_step(RuntimeError("unavailable")), "unclassified")
        with patch("rbox.remote.status", side_effect=RuntimeError("unavailable")):
            with self.assertRaisesRegex(reachability.ProbeError, "dns"):
                ensure.ensure(fleet.Remote(self.box))

    def test_simular_errors_without_exit_prefix_preserve_auth_and_command_precedence(self) -> None:
        for message in ("simular: stream truncated", "simular: transport unavailable",
                        "Simular MCP request failed"):
            with self.subTest(message=message):
                error = RuntimeError(message.swapcase())
                self.assertEqual(reachability.failing_step(error), "tcp")
                self.assertEqual(reachability.failing_step(error, started=True), "remote-command")
                self.assertEqual(reachability.failing_step(
                    RuntimeError("Permission denied; " + message)), "ssh-auth")

    def test_offline_transfer_uses_bounded_fallback_probe_and_never_starts_pipeline(self) -> None:
        peers = [replace(self.peers[0], online=False)]
        with patch("rbox.remote.status", return_value=peers), patch.object(runner, "pipeline") as pipeline, \
                patch.object(runner, "run", side_effect=[
                    runner.Result(1, stderr=b"unknown subcommand: ssh"),
                    runner.Result(255, stderr=b"Connection refused")]) as run:
            with self.assertRaisesRegex(reachability.ProbeError, r"box-a: offline \(tailnet-offline\)"):
                fleet.Remote(self.box).transfer("cat", timeout=3600)
        pipeline.assert_not_called()
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0][0], "ssh")
        self.assertIn("ConnectTimeout=5", run.call_args.args[0])
        self.assertLessEqual(run.call_args.kwargs["timeout"], 10)

    def test_each_failing_step_is_shared_by_fleet_and_ensure(self) -> None:
        cases = (
            ("dns", runner.Result(255, stderr=b"Could not resolve hostname example.ts.net")),
            ("tailnet-offline", runner.Result(255, stderr=b"peer is offline")),
            ("tcp", runner.Result(255, stderr=b"Connection refused")),
            ("tcp", runner.Result(255, stderr=b"simular: stream truncated")),
            ("tcp", runner.Result(255, stderr=b"simular: transport unavailable")),
            ("tcp", runner.Result(255, stderr=b"Simular MCP request failed")),
            ("ssh-auth", runner.Result(255, stderr=b"Permission denied (publickey)")),
            ("remote-command", runner.Result(1, stderr=reachability.MARKER + b"df failed")),
            ("timeout", runner.CommandTimeout("ssh", 10, runner.Result(-9))),
        )
        for step, failure in cases:
            def fake(argv: list[str], **kwargs: object) -> runner.Result:
                if argv[-1] == "--help":
                    return runner.Result(0)
                if isinstance(failure, BaseException):
                    raise failure
                return failure

            with self.subTest(step=step), patch.object(cli, "status", return_value=self.peers), patch(
                    "rbox.remote.status", return_value=self.peers), patch.object(
                    runner, "run", side_effect=fake):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main(["status", "--json"]), 0)
                sample = json.loads(output.getvalue())["boxes"][0]
                self.assertEqual(sample["probe_step"], step)
                self.assertGreater(sample["probe_at"], 0)
                self.assertGreaterEqual(sample["probe_age_s"], 0)
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main(["list"]), 0)
                self.assertIn(step, output.getvalue())
                self.assertIn("PROBE_AGE", output.getvalue())
                with contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(cli.main(["ensure", "box-a"]), 1)
                self.assertIn(step, errors.getvalue())
                self.assertIn("probe age", errors.getvalue())

    def test_remote_start_marker_identifies_command_timeout_without_stdout(self) -> None:
        timeout = runner.CommandTimeout("ssh", 10, runner.Result(-9, stderr=reachability.MARKER))
        with patch("rbox.remote.status", return_value=self.peers), patch.object(
                runner, "run", side_effect=[runner.Result(0), timeout, timeout]):
            sample = fleet.collect([self.box], self.peers)[0]
        self.assertEqual(sample.probe_step, "timeout")
        self.assertEqual(sample.probe, "timeout during remote-command")

    def test_failed_remote_command_does_not_reclassify_diagnostic_words_as_transport(self) -> None:
        result = runner.Result(1, stderr=reachability.MARKER + b"application: permission denied; offline")
        with patch("rbox.remote.status", return_value=self.peers), patch.object(
                runner, "run", side_effect=[runner.Result(0), result]):
            sample = fleet.collect([self.box], self.peers)[0]
        self.assertEqual(sample.probe_step, "remote-command")

    def test_stopped_backend_reports_tailnet_step_in_status_and_ensure(self) -> None:
        error = ValueError("Tailscale is not running (BackendState Stopped); run: tailscale up")
        with patch.object(cli, "status", side_effect=error), patch(
                "rbox.remote.status", side_effect=error), patch.object(runner, "run") as run:
            with contextlib.redirect_stdout(io.StringIO()) as output, \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["status", "--json"]), 1)
            self.assertEqual(json.loads(output.getvalue())["boxes"][0]["probe_step"], "tailnet-offline")
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.main(["list"]), 1)
            self.assertIn("tailnet-offline", errors.getvalue())
            self.assertIn("probe age", errors.getvalue())
            with self.assertRaisesRegex(reachability.ProbeError, "tailnet-offline.*probe age"):
                ensure.ensure(fleet.Remote(self.box))
        run.assert_not_called()

    def test_missing_peer_has_same_dns_step_and_age_for_all_commands(self) -> None:
        with patch.object(cli, "status", return_value=[]), patch("rbox.remote.status", return_value=[]):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["status", "--json"]), 0)
            self.assertEqual(json.loads(output.getvalue())["boxes"][0]["probe_step"], "dns")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["list"]), 1)
            self.assertIn("dns (probe age", output.getvalue())
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.main(["ensure", "box-a"]), 1)
            self.assertIn("dns (probe age", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
