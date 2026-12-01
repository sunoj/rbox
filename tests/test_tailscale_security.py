# OAuth wire contract and credential confidentiality regression tests.
# Uses unittest with temporary files and mocked urllib; never makes network calls.
import base64
import contextlib
import io
import unittest
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from unittest.mock import MagicMock, patch

from rbox import cli, config, ensure, runner
from rbox.remote import Remote
from rbox.tailscale import api
from rbox.tailscale.credentials import Credentials
import test_core


class CredentialTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def configure(self, contents: bytes = b"synthetic-secret\n") -> None:
        self.secret = self.root / "secret"
        self.secret.write_bytes(contents)
        self.secret.chmod(0o600)
        with config.config_path().open("a") as stream:
            stream.write('\n[tailscale]\ntailnet="-"\noauth_client_id="k000example"\n'
                         'oauth_secret_file="~/secret"\n')

    def test_private_secret_loads_and_repr_hides_it(self) -> None:
        self.configure()
        credentials = config.load_tailscale()
        self.assertIsNotNone(credentials)
        assert credentials is not None
        self.assertEqual(credentials.secret, "synthetic-secret")
        self.assertNotIn(credentials.secret, repr(credentials))
        self.assertEqual(config.load()[0].name, "box-a")

    def test_group_or_world_readable_secret_refused_without_output_leak(self) -> None:
        self.configure()
        for mode in (0o640, 0o604, 0o644):
            self.secret.chmod(mode)
            output = io.StringIO()
            with self.subTest(mode=mode), patch.object(api, "transport") as transport:
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    self.assertEqual(cli.main(["prune-stale"]), 1)
                self.assertIn("group- or world-readable", output.getvalue())
                self.assertNotIn("synthetic-secret", output.getvalue())
                transport.assert_not_called()
            with self.assertRaisesRegex(ValueError, "group- or world-readable"):
                config.load()

    def test_missing_credentials_never_contact_status_or_api(self) -> None:
        output = io.StringIO()
        with patch.object(api, "transport") as transport, patch("rbox.tailscale.prune.status") as status:
            with contextlib.redirect_stderr(output):
                self.assertEqual(cli.main(["prune-stale"]), 1)
        self.assertIn("no tailscale credentials configured", output.getvalue())
        status.assert_not_called()
        transport.assert_not_called()

    def test_list_and_ensure_without_credentials_never_contact_api(self) -> None:
        with patch.object(api, "transport") as transport, patch("rbox.cli.status", return_value=self.peers), patch("rbox.fleet.probe", side_effect=RuntimeError("unreachable")):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["list"]), 0)
                with patch.object(Remote, "execute", return_value=runner.Result(0, ensure.stamp(self.box).encode())):
                    self.assertEqual(cli.main(["ensure", "box-a"]), 0)
        transport.assert_not_called()

    def test_invalid_secret_contents_are_not_echoed(self) -> None:
        self.configure()
        for content in (b"", b"synthetic-secret\nsecond-line\n", b"synthetic-secret\xff"):
            self.secret.write_bytes(content)
            with self.assertRaises(ValueError) as failure:
                config.load()
            self.assertNotIn("synthetic-secret", str(failure.exception))

    def test_invalid_table_and_missing_file_are_rejected(self) -> None:
        for table in ('tailscale="synthetic-secret"\n', '[tailscale]\n',
                      '[tailscale]\ntailnet="-"\noauth_client_id="k000example"\n'
                      'oauth_secret_file="~/missing"\n'):
            config.config_path().write_text(table + '[[box]]\nname="box-a"\n')
            with self.assertRaises(ValueError) as failure:
                config.load()
            self.assertNotIn("synthetic-secret", str(failure.exception))

    def test_http_failure_is_redacted_in_cli_output_and_ensure_warning(self) -> None:
        self.configure()
        for arguments in (["prune-stale"], ["list"], ["ensure", "box-a"]):
            failure = HTTPError(api.BASE_URL, 403, "synthetic-secret", None,
                                io.BytesIO(b"synthetic-secret"))
            self.addCleanup(failure.close)
            output = io.StringIO()
            with self.subTest(arguments=arguments), patch.object(api.request, "urlopen", side_effect=failure):
                with patch.object(Remote, "execute", return_value=runner.Result(0, ensure.stamp(self.box).encode())):
                    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                        self.assertEqual(cli.main(arguments), 0 if arguments[0] == "ensure" else 1)
            self.assertIn("HTTP 403", output.getvalue())
            self.assertNotIn("synthetic-secret", output.getvalue())
            if arguments[0] == "ensure":
                self.assertIn("warning:", output.getvalue())


class ApiTests(unittest.TestCase):
    def test_wire_contract_and_timeout(self) -> None:
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.side_effect = [b'{"access_token":"synthetic-token"}', b'{"devices":[]}', b"", b""]
        with patch.object(api.request, "urlopen", return_value=response) as open_url:
            client = api.Client(Credentials("example.ts.net", "k000example", "synthetic-secret"))
            self.assertEqual(client.devices(), [])
            client.delete(api.DeviceId("123"))
            client.rename(api.DeviceId("456"), "box-a")
        requests = [call.args[0] for call in open_url.call_args_list]
        self.assertEqual([req.get_method() for req in requests], ["POST", "GET", "DELETE", "POST"])
        self.assertEqual([req.full_url for req in requests], [api.BASE_URL + path for path in
                         ("/oauth/token", "/tailnet/example.ts.net/devices", "/device/123", "/device/456/name")])
        self.assertEqual(requests[0].data, b"grant_type=client_credentials")
        basic = base64.b64encode(b"k000example:synthetic-secret").decode()
        self.assertEqual(requests[0].get_header("Authorization"), "Basic " + basic)
        self.assertEqual(requests[0].get_header("Content-type"), "application/x-www-form-urlencoded")
        self.assertEqual(requests[1].get_header("Authorization"), "Bearer synthetic-token")
        self.assertEqual(requests[3].data, b'{"name": "box-a"}')
        self.assertTrue(all(call.kwargs["timeout"] <= 15 for call in open_url.call_args_list))

    def test_transport_failures_never_echo_secret_or_response_body(self) -> None:
        failures = [HTTPError(api.BASE_URL, 403, "synthetic-secret", None,
                              io.BytesIO(b"synthetic-secret")),
                    URLError("synthetic-secret"), TimeoutError("synthetic-secret"),
                    ValueError("synthetic-secret"), IncompleteRead(b"synthetic-secret")]
        for failure in failures:
            if isinstance(failure, HTTPError):
                self.addCleanup(failure.close)
            with self.subTest(kind=type(failure)), patch.object(api.request, "urlopen", side_effect=failure):
                with self.assertRaises(api.ApiError) as caught:
                    api.Client(Credentials("-", "k000example", "synthetic-secret"))
                self.assertNotIn("synthetic-secret", str(caught.exception))

    def test_invalid_responses_never_echo_contents(self) -> None:
        for response in (b"synthetic-secret", b'"synthetic-secret"', b'{"error":"synthetic-secret"}'):
            with patch.object(api, "transport", return_value=response):
                with self.assertRaises(api.ApiError) as caught:
                    api.Client(Credentials("-", "k000example", "synthetic-secret"))
                self.assertNotIn("synthetic-secret", str(caught.exception))

    def test_malformed_device_inventory_fails_before_mutation(self) -> None:
        for response in (b'{"devices":null}', b'{"devices":[{"id":"synthetic-secret"}]}'):
            with patch.object(api, "transport", side_effect=[b'{"access_token":"example"}', response]) as transport:
                client = api.Client(Credentials("-", "k000example", "synthetic-secret"))
                with self.assertRaises(api.ApiError) as caught:
                    client.devices()
                self.assertNotIn("synthetic-secret", str(caught.exception))
                self.assertEqual(transport.call_count, 2)
