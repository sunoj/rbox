# Remote-only lifecycle reservation and target status acceptance test.
# Uses the isolated runner transport from remote_workflow; Python stdlib only.
import json
import os
import platform
import unittest

from remote_workflow import RemoteWorkflow
from clean_support import ABOVE_FLOOR_KIB
from process_support import FixtureCase


@unittest.skipUnless(os.environ.get("RBOX_REMOTE_E2E") == "1" and platform.system() == "Linux",
                     "E2E execution requires opt-in on the remote Linux box")
class RemoteTargetCap(FixtureCase):
    setUp = RemoteWorkflow.setUp
    install_transport = RemoteWorkflow.install_transport
    command = RemoteWorkflow.command

    def test_symlinked_repo_target_runs_and_reports_unknown_size(self) -> None:
        external = self.box_home / "external-target"
        external.mkdir()
        artifact = external / "keep"
        artifact.write_text("preserved")
        parent = self.box_home / ".rbox/target"
        parent.mkdir()
        (parent / "demo").symlink_to(external, target_is_directory=True)
        result = self.command("run", "box-a", "--repo", "demo", "--", "true").check()
        self.command("wait", "box-a", result.stdout.decode().strip(), "--timeout", "10").check()
        self.assertIn(b"skipped", result.stderr)
        self.assertEqual(artifact.read_text(), "preserved")
        report = json.loads(self.command("status", "--json").check().stdout)["boxes"][0]
        self.assertEqual(report["probe"], "ok")
        self.assertIsNone(report["target_gib"]["demo"])

    def test_low_disk_reclaims_largest_repo_incremental_before_starting(self) -> None:
        self.config.write_text('[scheduling.target_caps]\ndemo=12\n[[box]]\nname="box-a"\n')
        target = self.box_home / ".rbox/target/demo"
        incremental = target / "debug/incremental"
        incremental.mkdir(parents=True)
        (incremental / "object").write_bytes(b"x" * 32768)
        (target / "debug/keep").write_text("reusable")
        df = self.tools / "df"
        df.write_text(f'#!/bin/sh\nfree={ABOVE_FLOOR_KIB}\n'
                      'test ! -d "$HOME/.rbox/target/demo/debug/incremental" || free=1024\n'
                      'printf "Filesystem 1024-blocks Used Available Capacity Mounted on\\n'
                      'fixture 99999999 1 %s 1%% /\\n" "$free"\n')
        df.chmod(0o700)
        result = self.command("run", "box-a", "--repo", "demo", "--", "true").check()
        self.command("wait", "box-a", result.stdout.decode().strip(), "--timeout", "10").check()
        self.assertFalse(incremental.exists())
        self.assertTrue((target / "debug/keep").exists())
        self.assertIn(b"reclaimed incremental", result.stderr)

    def test_detached_job_reserves_target_until_exit_and_status_reports_size(self) -> None:
        target = self.box_home / ".rbox/target/demo"
        target.mkdir(parents=True)
        artifact = target / "artifact"
        artifact.write_bytes(b"x" * 32768)
        os.utime(artifact, (1, 1))
        os.utime(target, (1, 1))
        job = (self.command("run", "box-a", "--repo", "demo", "--", "sleep", "3")
               .check().stdout.decode().strip())
        report = json.loads(self.command("status", "--json").check().stdout)
        self.assertGreater(report["boxes"][0]["target_gib"]["demo"], 0)
        refused = self.command("clean", "box-a", "--repo", "demo", "--level", "cache",
                               "--older-than", "0d", "--lock-timeout", "0")
        self.assertEqual(refused.code, 75, refused.stderr)
        self.assertTrue(artifact.exists())
        self.command("wait", "box-a", job, "--timeout", "10").check()
        self.command("clean", "box-a", "--repo", "demo", "--level", "cache",
                     "--older-than", "0d", "--lock-timeout", "0").check()
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
