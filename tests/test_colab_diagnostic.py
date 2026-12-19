# Failed Colab master diagnostics through hermetic CLI and SSH executables.
# Verifies captured bridge errors, private output suppression and no second bridge.
import shlex
import time
import unittest
from unittest.mock import patch

import colab_fakes
import test_colab
from rbox import runner
from rbox.colab import session, transport


class ColabDiagnosticTests(unittest.TestCase):
    def setUp(self) -> None:
        test_colab.ColabTests.setUp(self)
        colab_fakes.runtime(self.box)
        (self.root / "master-fail").touch()

    def failure(self, stderr: str) -> str:
        (self.root / "bridge-error").write_text(stderr)
        with self.assertRaises(RuntimeError) as caught:
            transport.ssh_argv(self.box)
        return str(caught.exception)

    def generic(self) -> str:
        home = session.directory(self.box.name)
        return f"Colab SSH master failed (ssh exit code 255); details in {home}/bridge.err and master.err"

    def test_stale_session_names_cause_and_manual_remedy(self) -> None:
        message = self.failure(
            "[colab] Already-active SSH session (HTTP 429): another `colab ssh` "
            "is connected to this runtime. Disconnect it and retry.\n")
        home = session.directory(self.box.name)
        self.assertEqual(message,
            "box-e: Colab runtime runtime-one already has an SSH session (HTTP 429). "
            "If no other client uses this box, the vendor kept a session from a dropped "
            "connection; replace the runtime: rbox stop box-e, then rbox ensure box-e")
        calls = colab_fakes.calls(self.root, "colab cli")
        self.assertEqual([row[2] for row in calls], ["sessions", "ssh"])
        self.assertEqual(calls[-1], ["--config", str(home / "sessions.json"), "ssh",
                                   "--proxy-mode", "-s", self.box.machine,
                                   "-i", str(home / "id_ed25519")])
        self.assertEqual(sum("-fN" in row for row in colab_fakes.calls(self.root, "ssh")), 1)

    def test_private_lines_are_never_surfaced(self) -> None:
        private = 'token=fixture-private https://example.invalid/?secret=fixture-private'
        for stderr in (private, '{"endpoint":"runtime-one","token":"fixture-private"}',
                       "[colab] Already-active SSH session (HTTP 429): " + private):
            with self.subTest(stderr=stderr):
                message = self.failure(stderr)
                self.assertNotIn("fixture-private", message)
                self.assertNotIn("https://", message)
                self.assertNotIn("discarded bridge stdout", message)
        self.assertIn("HTTP 429", message)

    def test_unknown_failure_keeps_ssh_exit_code(self) -> None:
        self.assertEqual(self.failure("unrecognised private response"), self.generic())

    def test_fresh_runtime_master_is_retried_until_it_accepts_ssh(self) -> None:
        (self.root / "master-fail").unlink()
        (self.root / "master-fail-times").write_text("2")
        home = session.directory(self.box.name)
        (home / "allocated").write_text(f"{time.time()} runtime-one\n")
        with patch.object(transport, "RETRY_SECONDS", 0):
            transport.ssh_argv(self.box)
        self.assertEqual(sum("-fN" in row for row in colab_fakes.calls(self.root, "ssh")), 3)
        self.assertIn("kex_exchange_identification", (home / "master.err").read_text())

    def test_old_or_classified_failures_are_not_retried(self) -> None:
        home = session.directory(self.box.name)
        now = time.time()
        # Too old for another attempt inside the window, from the future, or another runtime.
        for record in (f"{now - transport.WARMUP_SECONDS + 1} runtime-one", f"{now + 3600} runtime-one",
                       f"{now} runtime-two", "garbage"):
            with self.subTest(record=record):
                (home / "allocated").write_text(record + "\n")
                self.assertEqual(self.failure(""), self.generic())
        (home / "allocated").write_text(f"{now} runtime-one\n")
        self.assertIn("HTTP 429", self.failure("(HTTP 429)"))
        self.assertEqual(sum("-fN" in row for row in colab_fakes.calls(self.root, "ssh")), 5)

    def test_timed_out_master_keeps_its_stderr(self) -> None:
        home = session.directory(self.box.name)
        timeout = runner.CommandTimeout("ssh", 30, runner.Result(-9, b"", b"stalled private"))
        real = runner.run

        def run(argv: list[str], **kwargs: object) -> runner.Result:
            if "-fN" in argv:
                raise timeout
            return real(argv, **kwargs)
        with patch.object(transport.runner, "run", side_effect=run), \
                self.assertRaises(runner.CommandTimeout):
            transport.ssh_argv(self.box)
        self.assertEqual((home / "master.err").read_bytes(), b"stalled private")

    def test_cli_timeout_names_the_call(self) -> None:
        home = session.directory(self.box.name)
        timeout = runner.CommandTimeout("colab", 120, runner.Result(-9, b"", b"private"))
        with patch.object(session.runner, "run", side_effect=timeout), \
                self.assertRaisesRegex(RuntimeError, "^Colab CLI new timed out after 120s$"):
            session.invoke(home, ["new", "-s", self.box.machine])
        self.assertEqual((home / "cli.err").read_bytes(), b"private")

    def test_documented_statuses_use_fixed_reasons(self) -> None:
        for status, reason in ((400, "rejected the SSH public key"),
                               (401, "authentication failed"), (403, "refused the SSH request"),
                               (404, "does not expose an SSH endpoint"),
                               (502, "SSH server is unreachable")):
            with self.subTest(status=status):
                message = self.failure(f"[colab] failure (HTTP {status}): private-response")
                self.assertEqual(message,
                    f"box-e: Colab runtime runtime-one {reason} (HTTP {status}).")

    def test_capture_is_private_and_truncated_before_each_attempt(self) -> None:
        home = session.directory(self.box.name)
        capture = home / "bridge.err"
        capture.write_text("old private contents")
        capture.chmod(0o644)
        self.assertIn("HTTP 429", self.failure("(HTTP 429)"))
        self.assertEqual(capture.read_text(), "(HTTP 429)")
        self.assertEqual(capture.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.failure(""), self.generic())
        self.assertEqual(capture.read_bytes(), b"")

    def test_only_last_64_kib_are_classified(self) -> None:
        self.assertEqual(self.failure("(HTTP 429)" + "x" * 65536), self.generic())
        self.assertIn("HTTP 401", self.failure("x" * 65536 + "(HTTP 401)"))

    def test_missing_capture_does_not_leak(self) -> None:
        home = session.directory(self.box.name)
        self.assertEqual(transport.master_failure(home, self.box, "runtime-one", 255), self.generic())

    def test_master_redirect_is_quoted_and_workers_never_bridge(self) -> None:
        home = self.root / "state with 'quotes' and % signs"
        home.mkdir(mode=0o700)
        (home / "sessions.json").write_bytes(
            (session.directory(self.box.name) / "sessions.json").read_bytes())
        with patch.object(session, "directory", return_value=home):
            with patch.object(runner, "pipeline", side_effect=AssertionError("second bridge")):
                self.assertIn("HTTP 429", self.failure("(HTTP 429)"))
            self.assertEqual((home / "bridge.err").read_text(), "(HTTP 429)")
            (self.root / "master-fail").unlink()
            worker = transport.ssh_argv(self.box)
        masters = [row for row in colab_fakes.calls(self.root, "ssh") if "-fN" in row]
        redirect = "2>>" + shlex.quote(str(home / "bridge.err"))
        for master in masters:
            proxy = next(arg for arg in master if arg.startswith("ProxyCommand="))
            self.assertTrue(proxy.endswith(redirect.replace("%", "%%")))
        self.assertIn("ProxyCommand=false", worker)
