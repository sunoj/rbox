# Frozen Colab tasks omit tailnet callbacks while full-trust Tailscale retains them.
# Exercises real local Git snapshots and payload archives without contacting any box.
import os
import tarfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox.config import Box, BoxName
from rbox.tasks import snapshot
import test_sync_history


class ColabSnapshotTests(unittest.TestCase):
    git = test_sync_history.SyncHistoryTests.git

    def setUp(self) -> None:
        test_sync_history.SyncHistoryTests.setUp(self)
        env = patch.dict(os.environ, HOME=str(self.root), XDG_STATE_HOME=str(self.root / "state"))
        env.start()
        self.addCleanup(env.stop)

    def test_callback_only_for_full_trust_tailscale(self) -> None:
        def freeze(target: Path) -> Path:
            path = target / "callback.json"
            path.write_text('{}')
            return path
        for via in ("colab", "tailscale"):
            box = Box(BoxName("box-e"), via=via, machine="rbox-box-e")
            with patch.object(snapshot.protocol, "freeze", side_effect=freeze) as callback:
                key = snapshot.create(box, str(self.source), ["true"], env=[],
                                      jobs_count=None, untracked=False)
            self.assertEqual(callback.call_count, int(via == "tailscale"))
            with tarfile.open(snapshot.task_directory(key) / "payload.tar") as archive:
                self.assertEqual("callback.json" in archive.getnames(), via == "tailscale")
