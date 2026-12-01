# Hermetic private HTTPS installation tests with mocked local service commands.
# Preserves setup diagnostics without printing private URLs or treating timeout as success.
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import runner
from rbox.results import service


class ServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_disabled_serve_timeout_preserves_diagnostics_and_explains_required_setup(self) -> None:
        output = b"Serve is not enabled on your tailnet.\nhttps://example.test/setup\n"
        failure = runner.CommandTimeout("tailscale", 30, runner.Result(-9, output))
        with patch.object(service.runner, "run", side_effect=failure):
            with self.assertRaisesRegex(RuntimeError, "Serve is disabled") as caught:
                service.expose(self.root)
        self.assertNotIn("https://", str(caught.exception))
        self.assertEqual((self.root / "serve-install.log").read_bytes(), output)
        self.assertFalse((self.root / "endpoint.json").exists())

    def test_failed_https_setup_cannot_be_treated_as_ready(self) -> None:
        with patch.object(service.runner, "run", return_value=runner.Result(1, b"", b"setup failed")):
            with self.assertRaisesRegex(RuntimeError, "HTTPS setup failed"):
                service.expose(self.root)
        self.assertEqual((self.root / "serve-install.log").read_bytes(), b"setup failed")

    def test_successful_https_setup_uses_private_background_route(self) -> None:
        with patch.object(service.runner, "run", return_value=runner.Result(0)) as invoke:
            service.expose(self.root)
        self.assertEqual(invoke.call_args.args[0],
                         ["tailscale", "serve", "--bg", "--https=9443", "--yes", service.TARGET])
        self.assertFalse((self.root / "serve-install.log").exists())

    def test_restart_skips_an_unregistered_receiver(self) -> None:
        with patch.object(service.platform, "system", return_value="Darwin"), \
             patch.object(service.runner, "run", return_value=runner.Result(113)) as invoke, \
             patch.object(service, "ready") as probe:
            self.assertFalse(service.restart())
        self.assertEqual([call.args[0][:2] for call in invoke.call_args_list], [["launchctl", "print"]])
        probe.assert_not_called()

    def test_restart_replaces_a_registered_receiver_and_waits_until_ready(self) -> None:
        with patch.object(service.platform, "system", return_value="Darwin"), \
             patch.object(service.runner, "run", return_value=runner.Result(0)) as invoke, \
             patch.object(service, "ready", side_effect=[False, True]):
            self.assertTrue(service.restart())
        self.assertEqual(invoke.call_args.args[0][:3], ["launchctl", "kickstart", "-k"])
        self.assertTrue(invoke.call_args.args[0][3].endswith("/" + service.LABEL))

    def test_restart_reports_a_receiver_that_never_becomes_ready(self) -> None:
        with patch.object(service.platform, "system", return_value="Darwin"), \
             patch.object(service.runner, "run", return_value=runner.Result(0)), \
             patch.object(service, "ready", return_value=False), \
             patch.object(service.time, "monotonic", side_effect=[0.0, 11.0]):
            with self.assertRaisesRegex(RuntimeError, "did not become ready"):
                service.restart()


if __name__ == "__main__":
    unittest.main()
