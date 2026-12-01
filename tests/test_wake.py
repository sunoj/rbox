# Wake configuration and HTTPS contract regressions using synthetic secrets and temporary state.
# Exercises the wake API with unittest; HTTP transport is always substituted.
import contextlib
import io
import json
import stat
import unittest
import urllib.error
from dataclasses import replace
from unittest.mock import patch

from rbox import config, wake
import test_core


class WakeTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        self.token = self.root / "wake-token"
        self.token.write_text("synthetic-wake-token\n")
        self.token.chmod(0o600)
        self.raw = {"url": "https://wake.example.com/start", "token_file": str(self.token)}
        self.enabled = replace(self.box, wake=wake.parse(self.raw))
        self.record = config.state_dir() / "wake" / "box-a"

    def test_exact_request_and_private_success_record(self) -> None:
        with patch.object(wake, "post", return_value=204) as post, \
                patch.object(wake.time, "time", return_value=1000), \
                contextlib.redirect_stdout(io.StringIO()) as output, \
                contextlib.redirect_stderr(io.StringIO()) as diagnostic:
            wake.wake(self.enabled, "submit")
        request = post.call_args.args[0]
        self.assertEqual(request.full_url, "https://wake.example.com/start")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(dict(request.header_items()), {
            "Authorization": "Bearer synthetic-wake-token", "Content-type": "application/json"})
        self.assertEqual(request.data, b'{"source": "rbox", "box": "box-a", "action": "submit"}')
        self.assertEqual(float(self.record.read_text()), 1000)
        self.assertEqual(stat.S_IMODE(self.record.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.record.parent.stat().st_mode), 0o700)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(diagnostic.getvalue(), "rbox: woke box-a\n")

    def test_success_debounces_across_actions_per_box_until_exact_boundary(self) -> None:
        with patch.object(wake, "post", return_value=200) as post, \
                patch.object(wake.time, "time", return_value=1000) as clock, \
                contextlib.redirect_stderr(io.StringIO()) as diagnostic:
            wake.wake(self.enabled, "ensure")
            diagnostic.seek(0)
            diagnostic.truncate()
            clock.return_value = 1599
            wake.wake(self.enabled, "run")
            self.assertEqual(post.call_count, 1)
            self.assertEqual(diagnostic.getvalue(), "")
            wake.wake(replace(self.enabled, name=config.BoxName("box-b")), "ssh")
            self.assertEqual(post.call_count, 2)
            clock.return_value = 1600
            wake.wake(self.enabled, "resume")
            self.assertEqual(post.call_count, 3)

    def test_zero_interval_and_invalid_or_future_records_do_not_suppress(self) -> None:
        self.record.parent.mkdir(parents=True)
        with patch.object(wake, "post", return_value=200) as post, \
                patch.object(wake.time, "time", return_value=1000), \
                contextlib.redirect_stderr(io.StringIO()):
            for value in ("garbage", "nan", "inf", "1001"):
                self.record.write_text(value)
                wake.wake(self.enabled, "ensure")
            unthrottled = replace(self.enabled, wake=replace(self.enabled.wake, min_interval=0))
            wake.wake(unthrottled, "ensure")
            wake.wake(unthrottled, "ensure")
        self.assertEqual(post.call_count, 6)

    def test_failures_are_nonfatal_unrecorded_redacted_and_retried(self) -> None:
        errors = [TimeoutError("synthetic-wake-token"),
                  urllib.error.URLError("synthetic-wake-token"),
                  urllib.error.HTTPError(self.raw["url"], 403, "synthetic-wake-token", {}, None),
                  OSError("synthetic-wake-token")]
        for failure in [301, 500, *errors]:
            with self.subTest(failure=type(failure).__name__), \
                    patch.object(wake, "post") as post, \
                    contextlib.redirect_stdout(io.StringIO()) as output, \
                    contextlib.redirect_stderr(io.StringIO()) as diagnostic:
                post.side_effect = [failure, failure]
                wake.wake(self.enabled, "resume")
                wake.wake(self.enabled, "resume")
                self.assertEqual(post.call_count, 2)
                self.assertFalse(self.record.exists())
                self.assertEqual(output.getvalue(), "")
                self.assertIn("continuing", diagnostic.getvalue())
                self.assertEqual(len(diagnostic.getvalue().splitlines()), 2)
                self.assertNotIn("synthetic-wake-token", diagnostic.getvalue())

    def test_absent_wake_does_not_touch_transport_or_state(self) -> None:
        with patch.object(wake, "post") as post, patch.object(config, "state_dir") as state:
            wake.wake(self.box, "ssh")
        post.assert_not_called()
        state.assert_not_called()

    def test_http_transport_has_timeout_and_refuses_redirects(self) -> None:
        with patch.object(wake.urllib.request, "build_opener") as factory:
            factory.return_value.open.return_value.__enter__.return_value.status = 202
            request = wake.urllib.request.Request(self.raw["url"], method="POST")
            self.assertEqual(wake.post(request), 202)
        factory.return_value.open.assert_called_once_with(request, timeout=10)
        handler = factory.call_args.args[0]
        self.assertIsNone(handler.redirect_request(request, None, 302, "redirect", {},
                                                   "https://other.example.com"))
