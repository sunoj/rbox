# A refused low-trust scan at resume must leave the task provably undelivered.
# Uses the real journal and frozen payload; transport and inspection are substituted.
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from rbox import runner, trust
from rbox.delivery import resume
from rbox.tasks import client, snapshot
import test_low_trust_uploads
import test_sync_history


class ResumeScanTests(unittest.TestCase):
    git = test_sync_history.SyncHistoryTests.git

    def setUp(self) -> None:
        test_low_trust_uploads.UploadTests.setUp(self)

    def test_refused_scan_leaves_delivery_unattempted(self) -> None:
        with patch.object(snapshot.ensure, "components", return_value={}), patch.object(trust, "scan"):
            key = snapshot.create(self.box, str(self.source), ["true"], env=["CI=1"],
                                  jobs_count=None, untracked=False)
        refused = replace(self.box, repos=("other",))
        remote = SimpleNamespace(box=refused, lock_timeout=None, expected_identity=None,
                                 command_argv=Mock(return_value=[]), state=SimpleNamespace(data={}),
                                 peer=SimpleNamespace(identity=("m_example", "created")),
                                 execute=Mock(return_value=runner.Result(0, b"boot-a\n")))
        with patch.object(client, "remote_for", return_value=remote), patch.object(
            client, "inspect_and_remember", return_value=({"state": "MISSING"}, {})
        ), patch.object(client, "require_frozen"), self.assertRaisesRegex(ValueError, "repos list"):
            resume.deliver(key, 1)
        self.assertFalse(snapshot.journal().get(key).delivery_attempted)


if __name__ == "__main__":
    unittest.main()
