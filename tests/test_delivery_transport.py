# Hermetic Tailscale path diagnostics for authenticated task delivery progress.
# Status fixtures are synthetic; all CLI calls are replaced at the shared runner boundary.
import json
import unittest
from unittest.mock import patch

from rbox import runner
from rbox.tailscale.path import transport


class TransportTests(unittest.TestCase):
    def status(self, **fields: object) -> runner.Result:
        peer = {"ID": "box-a", "PublicKey": "synthetic-key", **fields}
        return runner.Result(0, json.dumps({"Peer": {"fixture": peer}}).encode())

    def test_direct_path_takes_precedence_over_home_relay(self) -> None:
        with patch.object(runner, "run", return_value=self.status(CurAddr="synthetic", Relay="sin")) as run:
            self.assertEqual(transport(("box-a", "synthetic-key")), "direct")
        run.assert_called_once_with(["tailscale", "status", "--json"], timeout=5)

    def test_relay_region_is_reported_for_matching_identity(self) -> None:
        with patch.object(runner, "run", return_value=self.status(CurAddr="", Relay="sin")):
            self.assertEqual(transport(("box-a", "synthetic-key")), "relay (DERP sin)")
            self.assertEqual(transport(("box-b", "synthetic-key")), "")

    def test_unavailable_or_invalid_status_omits_transport(self) -> None:
        for result in (runner.Result(1), runner.Result(0, b"invalid"), runner.Result(0, b"{}"),
                       self.status(Relay="sin\ninvalid")):
            with patch.object(runner, "run", return_value=result):
                self.assertEqual(transport(("box-a", "synthetic-key")), "")
        with patch.object(runner, "run", side_effect=OSError("unavailable")):
            self.assertEqual(transport(("box-a", "synthetic-key")), "")
