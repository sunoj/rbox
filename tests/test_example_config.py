# The shipped example configuration must load, with and without its commented optional sections.
# Keeps examples/boxes.toml and docs/configuration.md from drifting away from the parser.
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import config

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/boxes.toml"
# The Tailscale and wake parsers read their secret files at load, so those stay commented.
SKIPPED = ("wake =", "[tailscale]", "tailnet =", "oauth_client_id", "oauth_secret_file")


def uncommented(text: str) -> str:
    """Enable every commented TOML line except the sections whose secret files do not exist."""
    lines = []
    for line in text.splitlines():
        match = re.fullmatch(r"# ((?:\[|[a-z_]+ = ).*)", line)
        enable = match is not None and not any(key in line for key in SKIPPED)
        lines.append(match.group(1) if match is not None and enable else line)
    return "\n".join(lines) + "\n"


class ExampleConfigTests(unittest.TestCase):
    def load(self, text: str) -> list[config.Box]:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "boxes.toml"
            path.write_text(text)
            with patch.dict(os.environ, {"RBOX_CONFIG": str(path)}):
                return config.load()

    def test_example_loads_as_shipped(self) -> None:
        boxes = self.load(EXAMPLE.read_text())
        self.assertEqual([box.name for box in boxes], ["box-a", "box-b"])
        self.assertEqual(boxes[0].scheduling, config.Scheduling())
        self.assertEqual(boxes[1].distro, "arch")
        self.assertEqual(boxes[1].free_floor_gib, 3)

    def test_optional_keys_in_comments_are_valid(self) -> None:
        text = uncommented(EXAMPLE.read_text())
        boxes = {box.name: box for box in self.load(text)}
        self.assertEqual(boxes["box-a"].exclude_repos, ("demo",))
        self.assertEqual(boxes["box-a"].host_key, "follow")
        self.assertEqual(boxes["box-a"].after_ensure, ("echo", "ensured {node}"))
        self.assertEqual(boxes["box-a"].scheduling.preferred, {"demo": "box-a"})
        self.assertEqual(boxes["box-c"].repos, ("demo",))
        self.assertEqual(boxes["box-d"].devin, config.DevinSession("0123456789abcdef0123456789abcdef", 2))
        self.assertEqual(boxes["box-e"].gpu, "T4")


if __name__ == "__main__":
    unittest.main()
