# Verify wake settings through public configuration loading and box parsing.
# Uses temporary synthetic token files; tests also execute against pre-wake configuration.
import json
import unittest

from rbox import config
import test_core


class WakeConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        self.token = self.root / "wake-token"
        self.token.write_text("synthetic-wake-token\n")
        self.token.chmod(0o600)
        self.raw = {"url": "https://example.com/hooks/box-a", "token_file": str(self.token)}

    def test_loads_optional_wake_private_token_and_default_interval(self) -> None:
        config.config_path().write_text(
            '[[box]]\nname="box-a"\n'
            'wake = {url="https://example.com/hooks/box-a", '
            f'token_file={json.dumps(str(self.token))}' + '}\n'
            '[[box]]\nname="box-b"\n')
        first, second = config.load()
        self.assertEqual(first.wake.url, self.raw["url"])
        self.assertEqual(first.wake.token, "synthetic-wake-token")
        self.assertEqual(first.wake.min_interval, 600)
        self.assertIsNone(second.wake)
        self.assertNotIn("synthetic-wake-token", repr(first))
        box = config.parse_box({"name": "box-a", "wake": {
            **self.raw, "min_interval": 0, "token_file": "~/wake-token"}})
        self.assertEqual(box.wake.min_interval, 0)
        self.assertEqual(box.wake.token, first.wake.token)

    def test_invalid_configuration_is_rejected_at_box_boundary(self) -> None:
        invalid: list[object] = [None, False, [], "https://example.com", {},
                                {**self.raw, "extra": 1}]
        for url in ("http://example.com", "https://", "https://user@example.com",
                    "https://user:pass@example.com", "https://example.com:bad",
                    "https://example.com/ bad", "https://example.com/\n", 1):
            invalid.append({**self.raw, "url": url})
        for interval in (-1, True, 1.5, "600", None):
            invalid.append({**self.raw, "min_interval": interval})
        for token in (None, "", "  ", 1):
            invalid.append({**self.raw, "token_file": token})
        for raw in invalid:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                config.parse_box({"name": "box-a", "wake": raw})

    def test_secret_permissions_contents_and_missing_files_are_rejected(self) -> None:
        for mode in (0o640, 0o604, 0o644):
            self.token.chmod(mode)
            with self.subTest(mode=oct(mode)), self.assertRaisesRegex(ValueError, "chmod 600"):
                config.parse_box({"name": "box-a", "wake": self.raw})
        self.token.chmod(0o600)
        for content in ("", " \n", "first\nsecond\n"):
            self.token.write_text(content)
            with self.subTest(content=content), self.assertRaises(ValueError):
                config.parse_box({"name": "box-a", "wake": self.raw})
        self.token.unlink()
        with self.assertRaises(ValueError):
            config.parse_box({"name": "box-a", "wake": self.raw})
