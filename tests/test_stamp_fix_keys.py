# HiBoss key identity regressions using private fixture files and stdlib HMAC.
# Covers control rejection, single-newline normalization and length-prefixed derivation.
import hashlib
import hmac
import json
import unittest
from pathlib import Path

import test_core
from rbox import hiboss


class StampKeyTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def node(self, raw: bytes) -> hiboss.Environment:
        binary = self.root / "hiboss"
        binary.write_bytes(b"fixture binary")
        key = self.root / ".config/rbox/hiboss/box-a.key"
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_bytes(raw)
        key.chmod(0o600)
        node = hiboss.environment(hiboss.Settings("https://example.ts.net", Path(binary)), "box-a")
        assert node is not None
        return node

    def test_rejects_nul_and_other_controls_without_disclosing_key(self) -> None:
        for control in (*range(32), 127, 0x85):
            raw = ("synthetic-key" + chr(control) + "suffix").encode()
            with self.subTest(control=control):
                with self.assertRaises(ValueError) as error:
                    self.node(raw)
                self.assertIn("hiboss", str(error.exception))
                self.assertIn("control", str(error.exception))
                self.assertNotIn("synthetic-key", str(error.exception))
        with self.assertRaisesRegex(ValueError, "control"):
            self.node(b"synthetic-key\0")

    def test_strips_only_one_trailing_lf_and_preserves_spaces(self) -> None:
        first = self.node(b"synthetic-key").fingerprint()
        self.assertEqual(first, self.node(b"synthetic-key\n").fingerprint())
        for raw in (b" synthetic-key", b"synthetic-key ", b" "):
            with self.subTest(raw=raw):
                node = self.node(raw)
                self.assertEqual(json.loads(node.files["config.json"])["key"], raw.decode())
                self.assertNotEqual(first, node.fingerprint())
        for raw in (b"synthetic-key\n\n", b"synthetic-key\r\n"):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "control"):
                self.node(raw)

    def test_hmac_derives_fixed_length_key_from_length_prefixed_bytes(self) -> None:
        for text in ("synthetic-key", "k" * 80, "synthetic-\u00e9-key"):
            key = text.encode()
            derived = hashlib.sha256(len(key).to_bytes(8, "big") + key).digest()
            content = b'{"server":"https://example.ts.net"}'
            expected = hmac.new(derived, content, hashlib.sha256).hexdigest()
            self.assertEqual(json.loads(self.node(key).fingerprint())["config.json"], expected)
