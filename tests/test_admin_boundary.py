# Preserve generated production administration bytes and verify isolated command overrides.
# Uses fixture boxes and unittest mocks; never executes privileged commands.
import hashlib
import os
import unittest
from unittest.mock import patch

from rbox import admin, config, ensure
from rbox.clean import timer


class AdminBoundaryTests(unittest.TestCase):
    def test_defaults_preserve_generated_scripts_byte_for_byte(self) -> None:
        box = config.Box(config.BoxName("box-a"))
        with patch.dict(os.environ), patch.object(ensure, "writer_script", return_value="fixture writer\n"), \
                patch("rbox.scheduling.uuid.uuid4") as identifier, \
                patch("rbox.scheduling.client_host", return_value="box-b"):
            identifier.return_value.hex = "a" * 32
            os.environ.pop(admin.OVERRIDE, None)
            scripts = (
                (ensure.script(box), "91cc49060d3a5041295d7ef567a39872d887e91a871075aaa7f6aac51eaba4da"),
                (ensure.bootstrap(box, "a" * 64, False),
                 "dcfb8acec90e5e488fbe14e7cc3a67305efae41229ffcd690f8dd2f467f0657a"),
                (ensure.bootstrap(box, "a" * 64, True, node=True),
                 "41308bd0af08d9fb626423234699ff32af470279081c576891ec80678aea268e"),
                (timer.probe(box).encode(),
                 "72713c8486047057eadd4dfe75e9f649390e343986448bf988198430b6443136"),
                (timer.worker(box).encode(),
                 "25ea263dd4f4385bcdd1bbcb9184d34fcf3bcc1e64f30c4d985d9d075d6f5049"),
            )
            for content, expected in scripts:
                with self.subTest(digest=expected):
                    self.assertEqual(hashlib.sha256(content).hexdigest(), expected)
            self.assertEqual(ensure.stamp(box),
                             "1fb62265ae96f941634a905e3a142f7795745c09c9a0a887a9bd36bb6232f56e")

    def test_override_quotes_paths_and_is_reversible(self) -> None:
        box = config.Box(config.BoxName("box-a"))
        with patch.dict(os.environ):
            os.environ.pop(admin.OVERRIDE, None)
            original = ensure.script(box)
            with patch.dict(os.environ, {admin.OVERRIDE: "/tmp/synthetic admin"}):
                source = ensure.bootstrap(box, "a" * 64, False).decode()
                for name in ("getent", "id", "runuser"):
                    self.assertIn(f"'/tmp/synthetic admin/{name}'", source)
                self.assertIn("PATH='/tmp/synthetic admin:" + admin.SYSTEM_PATH + "'", source)
                self.assertNotEqual(ensure.script(box), original)
            self.assertEqual(ensure.script(box), original)
