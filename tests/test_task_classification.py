# Hermetic regressions for preserved retry decisions and display-only transport diagnostics.
# Exercises classification, CLI receipts and reopened journals using only fixture transports.
from __future__ import annotations

import errno
import io
import json
import socket
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from rbox import cli, config, runner
from rbox.remote import Remote
from rbox.tasks import client, store
from rbox.tasks.files import digest
from rbox.tasks.model import Spec

KEY = "a" * 32
PHRASES = (
    ("timeout", "Connection timed out"),
    ("timeout", "context deadline exceeded"),
    ("connection reset", "Connection reset by peer"),
    ("connection reset", "Broken pipe"),
    ("connection reset", "Connection closed by example.ts.net port 22"),
    ("connection reset", "kex_exchange_identification: Connection closed"),
    ("unreachable", "Could not resolve hostname example.ts.net"),
    ("unreachable", "Temporary failure in name resolution"),
    ("unreachable", "No route to host"),
    ("unreachable", "Network is unreachable"),
    ("unreachable", "Connection refused"),
    ("offline", "box-a is offline"),
    ("offline", "box-a: offline"),
    ("transport error", "Command exited 255"),
    ("transport error", "simular: stream truncated"),
    ("transport error", "simular: transport unavailable"),
    ("transport error", "Simular MCP request failed"),
)
PERMANENT = (
    "Permission denied (publickey)",
    "tailnet policy does not permit",
)
POLICY_CONTEXTS = ("box-a-policy.example.ts.net", "/tmp/box-a/retry_policy.py")
MESSAGES = {
    "timeout": "Remote inspection timed out",
    "connection reset": "Inspection connection reset",
    "unreachable": "Remote inspection could not reach the box",
    "offline": "Remote inspection found the box offline",
    "transport error": "Remote inspection transport failed",
}


class TaskClassificationTests(unittest.TestCase):
    def test_typed_errors_keep_baseline_retry_decisions(self) -> None:
        errors = (PermissionError(), OSError(errno.EACCES, "Permission denied"),
                  OSError(errno.EPERM, "fixture"),
                  runner.CommandTimeout("policy.example.ts.net", 5, runner.Result(-9)))
        for error in errors:
            with self.subTest(error=error):
                self.assertTrue(client.transient(error))

    def test_os_error_labels_use_only_transport_errnos(self) -> None:
        cases = ((errno.ETIMEDOUT, "timeout"), (errno.ECONNRESET, "connection reset"),
                 (errno.EPIPE, "connection reset"), (errno.EHOSTUNREACH, "unreachable"),
                 (errno.ENETUNREACH, "unreachable"), (errno.ECONNREFUSED, "unreachable"),
                 (errno.ENOENT, "transport error"), (errno.EAGAIN, "transport error"),
                 (None, "transport error"))
        for number, kind in cases:
            with self.subTest(errno=number):
                error = OSError(number, "fixture", "/tmp/fixture")
                self.assertTrue(client.transient(error))
                self.assertEqual(client.observation_error(error)["classification"], kind)
        self.assertEqual(client.observation_error(TimeoutError())["classification"], "timeout")

    def test_every_resolver_errno_is_transient_and_unreachable(self) -> None:
        names = [name for name in dir(socket) if name.startswith("EAI_")]
        self.assertTrue(names)
        for name in names:
            with self.subTest(name=name):
                error = socket.gaierror(getattr(socket, name), "example.ts.net")
                self.assertTrue(client.transient(error))
                self.assertEqual(client.observation_error(error)["classification"], "unreachable")

    def test_command_timeout_has_timeout_label(self) -> None:
        error = runner.CommandTimeout("box-a", 10, runner.Result(-9))
        self.assertTrue(client.transient(error))
        self.assertEqual(client.observation_error(error)["classification"], "timeout")

    def test_embedded_transport_phrases_remain_transient(self) -> None:
        for kind, phrase in PHRASES:
            with self.subTest(phrase=phrase):
                error = RuntimeError("receiver traceback: " + phrase)
                self.assertTrue(client.transient(error))
                self.assertEqual(client.observation_error(error)["classification"], kind)

    def test_label_does_not_decide_retry_or_display_nontransient_errors(self) -> None:
        self.assertTrue(client.transient(RuntimeError("policy.example.ts.net: Connection timed out")))
        self.assertTrue(client.transient(RuntimeError("Command exited 255")))
        self.assertTrue(client.transient(ValueError("Connection timed out")))

    def test_policy_names_and_paths_preserve_every_transient_phrase(self) -> None:
        for context in POLICY_CONTEXTS:
            for _, phrase in PHRASES:
                with self.subTest(context=context, phrase=phrase):
                    self.assertTrue(client.transient(RuntimeError(f"{context}: {phrase.swapcase()}")))

    def test_real_policy_denial_overrides_every_transient_phrase(self) -> None:
        for suffix in ("", *("\n" + phrase for _, phrase in PHRASES)):
            with self.subTest(suffix=suffix):
                self.assertFalse(client.transient(RuntimeError("TAILNET POLICY DOES NOT PERMIT" + suffix)))


    def test_os_error_text_is_never_read(self) -> None:
        class UnreadableError(OSError):
            def __str__(self) -> str:
                raise AssertionError("OSError text must not be inspected")

        error = UnreadableError(errno.ETIMEDOUT, "fixture", "/tmp/policy/fixture")
        self.assertTrue(client.transient(error))
        self.assertEqual(client.observation_error(error)["classification"], "timeout")


class TaskClassificationCliTests(unittest.TestCase):
    def setUp(self) -> None:
        configuration = patch("rbox.config.load", return_value=[])
        configuration.start()
        self.addCleanup(configuration.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "tasks.sqlite"
        package = self.path.parent / "payload.tar.gz"
        package.write_bytes(b"frozen fixture")
        self.journal = store.Store(self.path)
        spec = Spec(KEY, "box-a", "builder", "demo", "c" * 40, ("true",), (), 1, "b" * 64, 0, 1)
        self.journal.accept(spec, digest(package), "LOCAL_PENDING")
        self.journal.bind(KEY, json.dumps(["fixture-node", "fixture-key"]), "boot-a")
        self.journal.observed(KEY, "RUNNING", None, "Original execution detail")
        self.before = self.journal.get(KEY).receipt()
        self.remote = Mock(spec=Remote)
        self.remote.box = config.Box(config.BoxName("box-a"))

    def policy_cli(self, message: str, action: str) -> tuple[int, str, str]:
        self.journal.update(KEY, state="LOCAL_PENDING")
        self.remote.execute.side_effect = [
            runner.Result(1, stderr=message.encode()),
            runner.Result(0, json.dumps({"id": KEY, "state": "MISSING"}).encode()),
        ]
        arguments = ["resume", KEY] if action == "resume" else ["task", KEY, "--wait", "--timeout", "10"]
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(client, "journal", side_effect=lambda: store.Store(self.path)), \
                patch.object(client, "task_directory", return_value=self.path.parent), \
                patch.object(client, "remote_for", return_value=self.remote), \
                patch.object(client, "Event"), \
                patch.object(client.time, "monotonic", return_value=0), \
                redirect_stdout(output), redirect_stderr(errors):
            code = cli.main(arguments)
        self.remote.transfer.assert_not_called()
        self.assertEqual(self.journal.get(KEY).state, "LOCAL_PENDING")
        self.assertEqual(self.journal.get(KEY).attempts, 0)
        return code, output.getvalue(), errors.getvalue()

    def test_policy_names_and_paths_preserve_resume_and_wait_exit_75(self) -> None:
        for context in POLICY_CONTEXTS:
            for _, phrase in PHRASES:
                for action in ("resume", "task --wait"):
                    with self.subTest(context=context, phrase=phrase, action=action):
                        code, output, errors = self.policy_cli(f"{context}: {phrase.swapcase()}", action)
                        self.assertEqual(code, 75)
                        if action == "resume":
                            self.assertEqual(output, "")
                            self.assertIn("delivery unconfirmed", errors)
                        else:
                            self.assertEqual(errors, "")
                            self.assertEqual(json.loads(output)["state"], "LOCAL_PENDING")

    def test_real_policy_denial_keeps_resume_and_wait_hard_errors(self) -> None:
        for suffix in ("", *("\n" + phrase for _, phrase in PHRASES)):
            for action in ("resume", "task --wait"):
                with self.subTest(suffix=suffix, action=action):
                    message = "TAILNET POLICY DOES NOT PERMIT" + suffix
                    code, output, errors = self.policy_cli(message, action)
                    self.assertEqual((code, output), (1, ""))
                    self.assertIn(message, errors)
                    self.assertIsNone(self.journal.get(KEY).observation_error)

    def inspect(self, error: BaseException, wait: bool) -> tuple[int, str, str]:
        self.remote.execute.side_effect = error
        output, errors = io.StringIO(), io.StringIO()
        arguments = ["task", KEY, "--timeout", "10"] + (["--wait"] if wait else [])
        with patch.object(client, "journal", side_effect=lambda: store.Store(self.path)), \
                patch.object(client, "task_directory", return_value=self.path.parent), \
                patch.object(client, "remote_for", return_value=self.remote), \
                patch.object(client, "Event"), \
                patch.object(client.time, "monotonic", side_effect=(0, 0, 10, 10)), \
                redirect_stdout(output), redirect_stderr(errors):
            code = cli.main(arguments)
        self.remote.transfer.assert_not_called()
        return code, output.getvalue(), errors.getvalue()

    def assert_sanitized(self, error: BaseException, kind: str, wait: bool) -> None:
        code, output, errors = self.inspect(error, wait)
        self.assertEqual(code, 124 if wait else 75)
        self.assertEqual(errors, "")
        receipt = json.loads(output)
        self.assertGreaterEqual(receipt.pop("observation_age_s"), 0)
        self.assertEqual(receipt, store.Store(self.path).get(KEY).receipt() | {"observation": "unreachable"})
        for field in ("state", "command_exit", "detail", "observed_at"):
            self.assertEqual(receipt[field], self.before[field])
        self.assertEqual(receipt["observation_error"], {
            "classification": kind,
            "message": MESSAGES[kind] + "; retry observation with the same task ID.",
        })
        for marker in ("policy", "example.ts.net", "transport-marker"):
            self.assertNotIn(marker, output)
            self.assertNotIn(marker.encode(), self.path.read_bytes())

    def test_every_transient_phrase_round_trips_with_prefixes_and_case(self) -> None:
        for kind, phrase in PHRASES:
            for prefix in ("", "ssh: ", "tailscale: "):
                for wait in (False, True):
                    with self.subTest(phrase=phrase, prefix=prefix, wait=wait):
                        error = runner.Result(255, stderr=(
                            "transport-marker\n" + prefix + phrase.swapcase()).encode())
                        with self.assertRaises(RuntimeError) as raised:
                            error.check()
                        self.assert_sanitized(raised.exception, kind, wait)

    def test_internal_timeouts_and_resolver_permission_collisions_stay_sanitized(self) -> None:
        cases = (("timeout", RuntimeError("Remote operation timed out")),
                 ("timeout", RuntimeError("Pipeline timed out after 5 s")),
                 ("unreachable", socket.gaierror(1, "example.ts.net transport-marker")),
                 ("unreachable", socket.gaierror(13, "example.ts.net transport-marker")))
        for kind, error in cases:
            for wait in (False, True):
                with self.subTest(error=error, wait=wait):
                    self.assertTrue(client.transient(error))
                    self.assert_sanitized(error, kind, wait)

    def test_permanent_phrases_override_other_lines_and_preserve_cli_output(self) -> None:
        for phrase in PERMANENT:
            for prefix in ("", "ssh: ", "tailscale: "):
                for wait in (False, True):
                    with self.subTest(phrase=phrase, prefix=prefix, wait=wait):
                        error = RuntimeError("Connection timed out\n" + prefix + phrase.swapcase())
                        code, output, errors = self.inspect(error, wait)
                        self.assertEqual((code, output, errors), (1, "", f"rbox: {error}\n"))
                        self.assertEqual(self.journal.get(KEY).receipt(), self.before)

    def test_unknown_and_policy_errors_use_unchanged_cli_path(self) -> None:
        for error in (RuntimeError("unknown error"), RuntimeError("unknown policy.example.ts.net timeout")):
            for wait in (False, True):
                with self.subTest(error=error, wait=wait):
                    with patch.object(client, "observation_error",
                                      side_effect=AssertionError("display called")):
                        code, output, errors = self.inspect(error, wait)
                    self.assertEqual((code, output, errors), (1, "", f"rbox: {error}\n"))
                    self.assertEqual(self.journal.get(KEY).receipt(), self.before)
