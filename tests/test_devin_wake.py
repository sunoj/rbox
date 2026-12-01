# Devin session wake: config validation, v3 API contract and the status-driven decisions.
# HTTP, clocks and probes are substituted; keys and session IDs are synthetic.
import contextlib
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import MagicMock, patch

from rbox import config, reachability, remote, wake as generic_wake
from rbox.devin import api, settings, wake
import test_core

SESSION = "0123456789abcdef0123456789abcdef"
ORG = "org-" + "a" * 32


class FakeClient:
    def __init__(self, *states: tuple[str, str | None]) -> None:
        self.states = list(states)
        self.sent: list[tuple[str, str]] = []

    def status(self, session: str) -> api.Status:
        status = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return api.Status(*status)

    def message(self, session: str, text: str) -> None:
        self.sent.append((session, text))


class DevinWakeTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        self.devin = replace(self.box, devin=settings.Session(SESSION, 3))

    def run_wake(self, client: FakeClient, action: str = "exec") -> str:
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            wake.wake(self.devin, action, client=client, sleep=lambda _: None)  # type: ignore[arg-type]
        return errors.getvalue()

    def test_working_session_is_left_alone(self) -> None:
        client = FakeClient(("running", "working"))
        self.assertEqual(self.run_wake(client), "")
        self.assertEqual(client.sent, [])

    def test_idle_running_session_is_asked_to_stay_awake_once(self) -> None:
        client = FakeClient(("running", "waiting_for_user"))
        self.assertIn("stay awake for 3 h", self.run_wake(client))
        self.assertEqual(len(client.sent), 1)
        self.assertEqual(client.sent[0][0], SESSION)
        self.assertIn("for the next 3 hours", client.sent[0][1])
        self.assertNotIn("box-a", client.sent[0][1])
        self.run_wake(client)
        self.assertEqual(len(client.sent), 1, "a second command within RESEND must not resend")
        self.assertFalse(wake.thawing(self.devin), "messaging a running session is not a wake")

    def test_thaw_window_expires(self) -> None:
        self.run_wake(FakeClient(("suspended", "inactivity"), ("running", "working")))
        woke = config.state_dir() / "devin" / "box-a.woke"
        self.assertTrue(wake.thawing(self.devin))
        written = float(woke.read_text())
        woke.write_text(f"{written - 170}\n")
        self.assertTrue(wake.thawing(self.devin), "the documented window is 180 s")
        woke.write_text(f"{written - 181}\n")
        self.assertFalse(wake.thawing(self.devin))

    def test_suspended_session_is_woken_and_awaited(self) -> None:
        client = FakeClient(("suspended", "inactivity"), ("claimed", None), ("running", "working"))
        text = self.run_wake(client)
        self.assertIn("woke box-a (Devin session inactivity)", text)
        self.assertEqual(len(client.sent), 1)
        self.assertEqual(client.states, [("running", "working")])
        self.assertTrue(wake.thawing(self.devin))
        self.assertFalse(wake.thawing(replace(self.devin, name=config.BoxName("box-z"))))

    def test_quota_suspension_and_ended_session_send_nothing(self) -> None:
        for state, expected in ((("suspended", "out_of_credits"), "suspended (out_of_credits); not woken"),
                                (("exit", None), "Devin session ended (exit)"),
                                (("error", None), "Devin session ended (error)")):
            with self.subTest(state=state):
                client = FakeClient(state)
                self.assertIn(expected, self.run_wake(client))
                self.assertEqual(client.sent, [])

    def test_submit_never_contacts_devin(self) -> None:
        client = MagicMock()
        self.assertEqual(self.run_wake(client, "submit"), "")
        client.status.assert_not_called()

    def test_api_failure_continues_without_raising(self) -> None:
        client = MagicMock()
        client.status.side_effect = api.ApiError("GET", 401)
        text = self.run_wake(client)
        self.assertIn("wake box-a failed: Devin API GET failed (HTTP 401: unauthorized); continuing", text)
        client.status.side_effect = RecursionError("maximum recursion depth exceeded")
        self.assertIn("wake box-a failed: maximum recursion depth exceeded; continuing", self.run_wake(client))

    def test_generic_wake_dispatches_devin_boxes(self) -> None:
        with patch("rbox.devin.wake.wake") as devin_wake:
            generic_wake.wake(self.devin, "run")
        devin_wake.assert_called_once_with(self.devin, "run")


    def test_completed_task_status_is_local_but_its_log_wakes(self) -> None:
        import argparse
        from types import SimpleNamespace
        from rbox import tasks
        record = SimpleNamespace(state="SUCCEEDED", spec=SimpleNamespace(box="box-a"))
        journal = MagicMock()
        journal.return_value.get.return_value = record
        for action, woken in (("task", False), ("resume", False), ("task-log", True), ("task-fetch", True)):
            with self.subTest(action=action), patch("rbox.config.load", return_value=[self.devin]), \
                    patch("rbox.tasks.snapshot.journal", journal), patch("rbox.wake.wake") as called:
                tasks.wake_task(argparse.Namespace(action=action, task="t", box=None))
                self.assertEqual(called.called, woken)

class DevinApiTests(unittest.TestCase):
    def test_status_and_message_requests(self) -> None:
        calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

        def fake(method: str, url: str, headers: dict[str, str], data: bytes | None) -> bytes:
            calls.append((method, url, headers, data))
            return b'{"status": "suspended", "status_detail": "inactivity"}' if method == "GET" else b""

        client = api.Client(ORG, "cog_synthetic")
        with patch.object(api, "transport", side_effect=fake):
            self.assertEqual(client.status(SESSION), api.Status("suspended", "inactivity"))
            client.message(SESSION, "hello")
        base = f"https://api.devin.ai/v3/organizations/{ORG}/sessions/{SESSION}"
        self.assertEqual([(c[0], c[1]) for c in calls], [("GET", base), ("POST", base + "/messages")])
        self.assertEqual(calls[0][2]["Authorization"], "Bearer cog_synthetic")
        self.assertEqual(json.loads(calls[1][3] or b""), {"message": "hello"})

    def test_status_fields_from_the_body_are_reduced_to_identifiers(self) -> None:
        body = b'{"status": "suspended", "status_detail": "\\u001b[31mX\\nrbox: fake line"}'
        with patch.object(api, "transport", return_value=body):
            self.assertEqual(api.Client(ORG, "cog_synthetic").status(SESSION), api.Status("suspended", "other"))

    def test_http_errors_carry_code_but_no_body(self) -> None:
        error = api.ApiError("POST", 410)
        self.assertEqual(str(error), "Devin API POST failed (HTTP 410: session ended)")
        self.assertEqual(str(api.ApiError("GET", None)), "Devin API GET failed")

    def test_redirects_are_refused(self) -> None:
        self.assertIsNone(api._NoRedirect().redirect_request(None, None, 302, "", {}, "https://x"))


class DevinConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)

    def write(self, box_extra: str, devin: str = "") -> None:
        config.config_path().write_text(devin + '[[box]]\nname="box-a"\ntrust="low"\nrepos=["r"]\n' + box_extra)

    def test_low_trust_tailscale_box_accepts_devin(self) -> None:
        key = self.root / "devin-key"
        self.write(f'devin = {{ session = "devin-{SESSION}" }}\n',
                   f'[devin]\napi_key_file = "{key}"\norg = "{ORG}"\n')
        box = config.load()[0]
        self.assertEqual(box.devin, settings.Session(SESSION, 2))
        self.assertEqual(settings.load(), settings.Settings(key, ORG))

    def test_invalid_devin_configuration_is_rejected(self) -> None:
        good = f'[devin]\napi_key_file = "/k"\norg = "{ORG}"\n'
        cases = ((f'devin = {{ session = "{SESSION}", awake_hours = 0 }}\n', good),
                 ('devin = { session = "nope" }\n', good),
                 (f'devin = {{ session = "{SESSION}" }}\n', ""),
                 (f'devin = {{ session = "{SESSION}" }}\nwake = {{ url = "https://w.example.com", '
                  'token_file = "/t" }\n', good),
                 (f'via = "colab"\nmachine = "m"\ndevin = {{ session = "{SESSION}" }}\n', good),
                 (f'devin = {{ session = "{SESSION}" }}\n', '[devin]\napi_key_file = "/k"\norg = "x"\n'))
        for extra, devin in cases:
            with self.subTest(extra=extra, devin=devin):
                self.write(extra, devin)
                with self.assertRaises(ValueError):
                    config.load()

    def test_key_file_needs_exact_mode_and_prefix(self) -> None:
        key = self.root / "devin-key"
        key.write_text("cog_synthetic_key\n")
        key.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "chmod 600"):
            settings.load_key(key)
        key.chmod(0o600)
        self.assertEqual(settings.load_key(key), "cog_synthetic_key")
        key.write_text("apk_wrong\n")
        with self.assertRaisesRegex(ValueError, "cog_"):
            settings.load_key(key)


class DevinOfflineRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)

    def attempts(self, box: config.Box, thawing: bool, failures: int) -> int:
        target = remote.Remote(box, quiet=True)
        target.peer = replace(self.peers[0], online=False)
        clock = [0.0]
        sample = MagicMock()
        sample.check.side_effect = [RuntimeError("peer is offline")] * failures + [None]
        with patch.object(target, "transport", return_value=["ssh"]), \
                patch("rbox.remote.devin_thawing", return_value=thawing), \
                patch.object(reachability, "probe", return_value=sample), \
                patch("rbox.remote.time.monotonic", side_effect=lambda: clock[0]), \
                patch("rbox.remote.time.sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)):
            try:
                target.check_offline(clock[0] + 3600, admin=False)
            except reachability.ProbeError:
                pass
        return sample.check.call_count

    def test_any_command_right_after_a_wake_retries_until_the_vm_answers(self) -> None:
        devin = replace(self.box, devin=settings.Session(SESSION))
        self.assertEqual(self.attempts(devin, thawing=True, failures=4), 5)

    def test_no_recent_wake_or_other_boxes_try_once(self) -> None:
        devin = replace(self.box, devin=settings.Session(SESSION))
        self.assertEqual(self.attempts(devin, thawing=False, failures=4), 1)
        self.assertEqual(self.attempts(self.box, thawing=True, failures=4), 1)


if __name__ == "__main__":
    unittest.main()
