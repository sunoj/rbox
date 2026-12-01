# Remote-only CLI regressions for stale peer hints, bounded walks and inspection retries.
# Uses isolated synthetic Tailscale homes on Linux; never changes real peer or task identities.
import json
import os
import platform
import time
import unittest
from pathlib import Path

import remote_workflow
from process_support import FixtureCase


@unittest.skipUnless(os.environ.get("RBOX_REMOTE_E2E") == "1" and platform.system() == "Linux",
                     "E2E execution requires opt-in on the remote Linux box")
class RemoteReachability(FixtureCase):
    setUp = remote_workflow.RemoteWorkflow.setUp
    install_transport = remote_workflow.RemoteWorkflow.install_transport
    command = remote_workflow.RemoteWorkflow.command
    prepare_tree = remote_workflow.RemoteWorkflow.prepare_tree
    commit = remote_workflow.RemoteWorkflow.commit

    def set_online(self, online: bool) -> Path:
        executable = self.tools / "tailscale"
        source = executable.read_text().replace("import os, sys, tempfile", "import os, sys, tempfile, json")
        fixture = remote_workflow.ROOT / "tests/fixtures/tailscale-status.json"
        original = f"    sys.stdout.buffer.write(Path({str(fixture)!r}).read_bytes())"
        replacement = (f"    raw = json.loads(Path({str(fixture)!r}).read_bytes())\n"
                       f'    raw["Peer"]["box-a"]["Online"] = {online!r}\n'
                       '    sys.stdout.buffer.write(json.dumps(raw).encode())')
        self.assertIn(original, source)
        executable.write_text(source.replace(original, replacement))
        return executable

    def test_stale_online_flag_and_renamed_dns_allow_status_list_and_ensure(self) -> None:
        self.set_online(False)
        sample = json.loads(self.command("status", "--json").check().stdout)["boxes"][0]
        self.assertFalse(sample["online"])
        self.assertEqual(sample["probe_step"], "ok")
        self.assertGreaterEqual(sample["probe_age_s"], 0)
        listed = self.command("list").check().stdout.decode()
        self.assertIn("box-a-1.example.ts.net", listed)
        self.assertIn("false -", listed)
        ensured = self.command("ensure", "box-a").check().stdout.decode()
        self.assertIn("reachability ok (probe age", ensured)
        self.assertIn("already ensured", ensured)

    def test_offline_peer_runs_only_one_true_probe_before_failing_any_command(self) -> None:
        executable = self.set_online(False)
        record = self.root / "offline-commands"
        branch = 'elif args[:1] == ["ssh"]:\n'
        fault = (branch + f'    Path({str(record)!r}).write_text(json.dumps(args))\n'
                 '    sys.stderr.write("Connection refused\\n")\n'
                 '    raise SystemExit(255)\n')
        executable.write_text(executable.read_text().replace(branch, fault))
        for arguments in (("ensure", "box-a"), ("status", "--json"), ("ssh", "box-a")):
            with self.subTest(command=arguments[0]):
                record.unlink(missing_ok=True)
                started = time.monotonic()
                result = self.command(*arguments)
                self.assertLessEqual(time.monotonic() - started, 10)
                self.assertEqual(result.code, 0 if arguments[0] == "status" else 1)
                self.assertIn(b"box-a: offline (tailnet-offline)", result.stdout + result.stderr)
                argv = json.loads(record.read_text())
                self.assertIn("ConnectTimeout=5", argv)
                self.assertEqual(argv[-1].splitlines()[-1], "true")
                if arguments[0] == "status":
                    self.assertEqual(json.loads(result.stdout)["boxes"][0]["probe_step"], "tailnet-offline")

    def test_large_target_keeps_fleet_reachable_and_reports_unknown_size(self) -> None:
        target = self.box_home / ".rbox/target/demo/debug/deps"
        target.mkdir(parents=True)
        for index in range(5000):
            (target / str(index)).touch()
        sample = json.loads(self.command("status", "--json").check().stdout)["boxes"][0]
        self.assertEqual(sample["probe"], "ok")
        self.assertIsNone(sample["target_gib"]["demo"])
        self.assertIsNotNone(sample["free_gib"])

    def test_full_inspection_timeout_recovers_original_task_in_same_wait(self) -> None:
        tree = self.prepare_tree()
        task = self.command("submit", "box-a", str(tree), "--", "sh", "-c",
                            'echo once >> "$HOME/invocations"; exit 7').check().stdout.decode().strip()
        self.command("resume", task).check()
        executable = self.tools / "tailscale"
        source = executable.read_text().replace("import os, sys, tempfile",
                                                "import os, sys, tempfile, shlex, time")
        marker = self.root / "inspection-timeout"
        fault = f'''    if shlex.split(args[2])[3:4] == ["inspect"] and not Path({str(marker)!r}).exists():
        Path({str(marker)!r}).write_text("timed out once")
        time.sleep(30)
'''
        self.assertIn('    environment = dict(os.environ, HOME=', source)
        executable.write_text(source.replace('    environment = dict(os.environ, HOME=',
                                             fault + '    environment = dict(os.environ, HOME='))
        result = self.command("task", task, "--wait", "--timeout", "8")
        self.assertTrue(marker.exists())
        receipt = json.loads(result.stdout)
        self.assertEqual((receipt["state"], result.code), ("FAILED", 7))
        self.assertEqual(receipt["command_exit"], 7)
        self.assertEqual(receipt["observation"], "reachable")
        self.assertIsNone(receipt["observation_error"])
        self.assertGreaterEqual(receipt["observation_age_s"], 0)
        self.assertEqual((self.box_home / "invocations").read_text(), "once\n")


if __name__ == "__main__":
    unittest.main()
