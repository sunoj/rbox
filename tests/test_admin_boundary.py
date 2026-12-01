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
                (ensure.script(box), "a26926c5f1ebd37463cc075144ef356cd4470693dfa2d2e19612bb373adba7a2"),
                (ensure.bootstrap(box, "a" * 64, False),
                 "df23c56653bfa5d6fda8ea208e771b5e828d9e16656313cd51d76e650f536149"),
                (ensure.bootstrap(box, "a" * 64, True, node=True),
                 "6be1fbf15646746dbffa414096519ab8870641044a8f11d49459f56799d4abcf"),
                (timer.probe(box).encode(),
                 "88108bd1dacc7aaa2e25fda8cdfc6c46ca677093d6262a889ed777c1fad68562"),
                (timer.worker(box).encode(),
                 "9647bcffb098206bf28dc52d9d9f80ddefacb34a62d824e6c92ae21a1ec9c818"),
            )
            for content, expected in scripts:
                with self.subTest(digest=expected):
                    self.assertEqual(hashlib.sha256(content).hexdigest(), expected)
            self.assertEqual(ensure.stamp(box),
                             "0fa12843b6b4cfa9394a5992c1dbb5d8371c8eb265d677105b6c496fa6ef7557")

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
