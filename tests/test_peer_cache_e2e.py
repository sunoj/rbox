# End-to-end sandbox path through the real bin/rbox process: a Tailscale CLI that prints the macOS
# sandbox failure (no JSON, exit 0) and an ssh that enforces the pinned host key like OpenSSH.
# The durable submit/resume/task class reuses the remote workflow box fixture (Linux only).
import json
import os
import platform
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/tailscale-status.json"
TAILSCALE = '''#!/bin/sh
live="$(dirname "$0")/tailscale-live"
if [ -n "${FAKE_LIVE:-}" ] && [ -x "$live" ]; then exec "$live" "$@"; fi
if [ -n "${FAKE_LIVE:-}" ]; then cat "$FAKE_LIVE"; exit 0; fi
printf 'The Tailscale CLI failed to start: Failed to load preferences.\\n\\n'
'''
SSH = f'''#!{sys.executable}
import os, subprocess, sys
args = sys.argv[1:]
options = dict(args[i + 1].split("=", 1) for i, word in enumerate(args) if word == "-o")
assert args[:2] == ["-F", "/dev/null"], args
assert options["StrictHostKeyChecking"] == "yes" and options["UpdateHostKeys"] == "no", options
with open(os.environ["FAKE_SSH_LOG"], "a") as log:
    log.write(" ".join(args) + "\\n")
pinned = open(options["UserKnownHostsFile"]).read().split("\\n")
if options["HostKeyAlias"] + " " + os.environ["FAKE_HOST_KEY"] not in pinned:
    sys.stderr.write("Host key verification failed.\\n")
    sys.exit(255)
target = next(word for word in args if "@" in word)
assert target.split("@")[1] == "100.64.0.2", target
home = os.environ.get("FAKE_BOX_HOME", os.environ["HOME"])
sys.exit(subprocess.run(["bash", "-c", args[-1]], env=dict(os.environ, HOME=home)).returncode)
'''
KEY = "ssh-ed25519 AAAAexamplefixturekey"


class SandboxPathTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name, text in (("tailscale", TAILSCALE), ("ssh", SSH)):
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        (self.root / "config/rbox").mkdir(parents=True)
        (self.root / "config/rbox/boxes.toml").write_text('[[box]]\nname = "box-a"\n')
        self.state = self.root / "state/rbox"
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(self.root),
                    "XDG_CONFIG_HOME": str(self.root / "config"), "XDG_STATE_HOME": str(self.root / "state"),
                    "RBOX_CONFIG": "", "FAKE_SSH_LOG": str(self.root / "ssh.log"), "FAKE_HOST_KEY": KEY}

    def rbox(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(ROOT / "bin/rbox"), *args], env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def prime(self, **record: object) -> None:
        """One live run fills the cache; the box's recorded identity comes from earlier live contact."""
        self.rbox("pick", FAKE_LIVE=str(FIXTURE))  # The outcome is irrelevant; the live status is what counts.
        self.assertTrue((self.state / "peers.json").exists())
        identity = ["synthetic-box-a", "nodekey:synthetic-box-a"]
        (self.state / "box-a.json").write_text(json.dumps({"identity": identity,
                                                           "ensure_stamp": "stamp", **record}))

    def test_sandboxed_legacy_command_is_refused_without_connection_or_state_writes(self) -> None:
        self.prime()
        before = {path.name: path.read_bytes() for path in self.state.iterdir()}
        result = self.rbox("ssh", "box-a", "--", "echo", "reached")
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("rbox: ssh needs a live Tailscale peer map; inside a sandbox use rbox submit/resume",
                      result.stderr)
        self.assertFalse((self.root / "ssh.log").exists())
        after = {path.name: path.read_bytes() for path in self.state.iterdir() if path.suffix != ".lock"}
        self.assertEqual(after, {name: data for name, data in before.items() if not name.endswith(".lock")})

    def test_a_different_host_key_fails_closed(self) -> None:
        self.prime()
        result = self.rbox("ensure", "box-a", FAKE_HOST_KEY="ssh-ed25519 AAAAimpostor")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("already ensured", result.stdout)
        self.assertIn("Host key verification failed", result.stderr)
        self.assertIn("HostKeyAlias=box-a-1.example.ts.net", (self.root / "ssh.log").read_text())

    def test_identity_mismatch_or_pending_reset_is_refused_before_any_connection(self) -> None:
        for record in ({"identity": ["other", "nodekey:other"]}, {"reset_pending": True}):
            with self.subTest(record=record):
                self.prime(**record)
                before = (self.state / "box-a.json").read_bytes()
                (self.root / "ssh.log").unlink(missing_ok=True)
                result = self.rbox("ensure", "box-a")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("refused: peer map from cache", result.stderr)
                self.assertFalse((self.root / "ssh.log").exists())
                self.assertEqual((self.state / "box-a.json").read_bytes(), before)


@unittest.skipUnless(os.environ.get("RBOX_REMOTE_E2E") == "1" and platform.system() == "Linux",
                     "E2E execution requires explicit opt-in on the remote Linux box")
class SandboxedTaskWorkflowTests(unittest.TestCase):
    """Only the durable workflow runs on a cached peer; legacy job commands never connect."""

    def setUp(self) -> None:
        sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "tests/e2e")]
        import remote_workflow
        self.fixture = remote_workflow.RemoteWorkflow("test_worktrees_at_one_head_sync_to_separate_checkouts")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        tools = self.fixture.tools
        (tools / "tailscale").rename(tools / "tailscale-live")
        for name, text in (("tailscale", TAILSCALE), ("ssh", SSH)):
            (tools / name).write_text(text)
            (tools / name).chmod(0o700)
        self.log = self.fixture.root / "ssh.log"
        self.fixture.environment.update(FAKE_SSH_LOG=str(self.log), FAKE_HOST_KEY=KEY,
                                        FAKE_BOX_HOME=str(self.fixture.box_home), FAKE_LIVE="1")
        self.fixture.command("ensure", "box-a").check()  # Live contact records identity and stamp.
        del self.fixture.environment["FAKE_LIVE"]

    def test_submit_resume_task_and_log_over_the_cached_peer(self) -> None:
        command = self.fixture.command
        self.assertIn(b"peer map from cache", command("ensure", "box-a").check().stderr)
        task = command("submit", "box-a", str(self.fixture.prepare_tree()), "--",
                       "cat", "tracked.txt").check().stdout.decode().strip()
        command("resume", task).check()
        result = json.loads(command("task", task, "--wait", "--timeout", "60").check().stdout)
        self.assertEqual((result["state"], result["command_exit"]), ("SUCCEEDED", 0))
        self.assertEqual(command("task-log", task).check().stdout, b"tracked.txt")
        self.assertIn("HostKeyAlias=box-a-1.example.ts.net", self.log.read_text())

    def test_legacy_job_commands_are_refused_without_a_connection(self) -> None:
        self.log.unlink(missing_ok=True)
        tree = str(self.fixture.prepare_tree())
        for argv in (["exec", "box-a", tree, "--", "true"], ["sync", "box-a", tree],
                     ["wait", "box-a", "0" * 32], ["log", "box-a", "0" * 32]):
            with self.subTest(argv=argv):
                result = self.fixture.command(*argv)
                self.assertEqual(result.code, 75, result.stderr)
                self.assertIn(b"needs a live Tailscale peer map; inside a sandbox use rbox submit/resume",
                              result.stderr)
        self.assertFalse(self.log.exists())
