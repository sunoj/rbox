# Arch configuration, selected bootstrap identity and frozen Debian compatibility.
# Uses stdlib unittest and temporary script copies; never contacts a box.
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import ensure
from rbox.config import parse_box
from rbox.runner import Result


FIXTURE = {"name": "box-a", "packages": ["build-essential", "libssl-dev", "pkg-config", "lld"],
           "tools": {"rust": "stable", "node": "22"}}
DEBIAN_STAMP = "75b05985424c3ab2c2f7f2d3408eb8bd16f8cdbe612f0629a9df5ca822390474"
DEBIAN_CONFIG = "f8bb776e45bebaeced1cf56680a57d6648d9a0541ec75fa9d5d6d5d6ff1cbb6f"


class ArchConfigTests(unittest.TestCase):
    def test_debian_defaults_preserve_frozen_base_hashes(self) -> None:
        for extra in ({}, {"distro": "debian"}):
            with self.subTest(extra=extra):
                box = parse_box(FIXTURE | extra)
                self.assertEqual(ensure.stamp(box), DEBIAN_STAMP)
                self.assertEqual(ensure.config_hash(box), DEBIAN_CONFIG)

    def test_distro_defaults_and_validation(self) -> None:
        self.assertEqual(parse_box({"name": "box-a"}).distro, "debian")
        self.assertEqual(parse_box({"name": "box-a", "distro": "arch"}).distro, "arch")
        for value in ("ubuntu", "Arch", "", None, 1, [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "debian.*arch"):
                parse_box({"name": "box-a", "distro": value})

    def test_arch_rejects_playwright_at_config_parse(self) -> None:
        raw = {"name": "box-a", "tools": {"node": "22", "playwright": "latest"}}
        parse_box(raw)
        with self.assertRaisesRegex(ValueError, "playwright.*arch"):
            parse_box(raw | {"distro": "arch"})

    def test_arch_selects_distinct_script_and_config_identity(self) -> None:
        box = parse_box(FIXTURE | {"distro": "arch"})
        script = ensure.script(box)
        self.assertIn((ensure.BOOTSTRAP / "base-arch.sh").read_bytes(), script)
        self.assertNotIn((ensure.BOOTSTRAP / "base.sh").read_bytes(), script)
        self.assertNotEqual(ensure.stamp(box), DEBIAN_STAMP)
        self.assertNotEqual(ensure.config_hash(box), DEBIAN_CONFIG)
        wrapper = ensure.bootstrap(box, ensure.stamp(box), False)
        self.assertIn(b'useradd -m -s /bin/bash builder', wrapper)

    def test_only_selected_base_script_changes_stamp(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("base.sh", "base-arch.sh", "profile-path.py"):
                (root / name).write_bytes((ensure.BOOTSTRAP / name).read_bytes())
            with patch.object(ensure, "BOOTSTRAP", root):
                debian = parse_box({"name": "box-a"})
                arch = parse_box({"name": "box-a", "distro": "arch"})
                before = {box.distro: ensure.stamp(box) for box in (debian, arch)}
                with (root / "base-arch.sh").open("ab") as stream:
                    stream.write(b'\n# changed\n')
                self.assertEqual(ensure.stamp(debian), before["debian"])
                self.assertNotEqual(ensure.stamp(arch), before["arch"])
                arch_stamp = ensure.stamp(arch)
                with (root / "base.sh").open("ab") as stream:
                    stream.write(b'\n# changed\n')
                self.assertEqual(ensure.stamp(arch), arch_stamp)
                self.assertNotEqual(ensure.stamp(debian), before["debian"])

    def test_pacman_lock_failure_has_actionable_hint(self) -> None:
        result = Result(1, b"", b"Pacman lock /var/lib/pacman/db.lck did not clear within 120 seconds")
        with self.assertRaisesRegex(RuntimeError, "wait for the active package manager"):
            ensure.check_completion(result)
