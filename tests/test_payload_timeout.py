# Bound remote payload reads and release locks even when the stdin writer stays open.
# Exercises generated bash through runner with fixture homes and coreutils on the build box.
from shell_support import run_script
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_core
from rbox import admin, config, ensure, jobs, runner, transfer
from shell_support import run_script


class PayloadScriptTests(unittest.TestCase):
    def test_checkout_receive_uses_sync_budget_after_lock_acquisition(self) -> None:
        script = transfer.checkout("~/work/demo", "a" * 40, lock_timeout=17, repo="demo")
        receive = "sync_idle_seconds=180"
        self.assertIn(receive, script)
        self.assertLess(test_core.job_lock_end(self, script, 17), script.index(receive))
        self.assertLess(script.index("trap 'code=$?; rm -rf"), script.index(receive))
        self.assertIn(f"sys.argv[2], 180.0, {transfer.SYNC_TIMEOUT!r})", script)

    def test_hiboss_receive_uses_ensure_budget_after_lock_acquisition(self) -> None:
        box = config.parse_box({"name": "box-a"})
        script = ensure.bootstrap(box, "stamp", True, node=True, lock_timeout=17).decode()
        receive = f'timeout {ensure.ENSURE_TIMEOUT:g}s tar -xzf - -C "$HIBOSS_PAYLOAD"'
        self.assertIn(receive, script)
        self.assertLess(script.index(jobs.lock_script(17)), script.index(receive))
        self.assertLess(script.index("trap 'rm -rf"), script.index(receive))
        self.assertIn("Payload receive requires coreutils timeout", script)

    def test_streamed_bootstrap_is_parsed_before_locking_in_a_subshell(self) -> None:
        box = config.parse_box({"name": "box-a"})
        script = ensure.bootstrap(box, "stamp", True).decode()
        self.assertTrue(script.startswith(f"(\nexport PATH={admin.SYSTEM_PATH}\nset -eu\n"))
        self.assertTrue(script.endswith("\n)\n"))


@unittest.skipUnless(shutil.which("timeout") and shutil.which("flock"), "requires coreutils and flock")
class PayloadBehaviorTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / ".rbox"
        self.root.mkdir()
        self.env = {**os.environ, "HOME": str(self.home), "TMPDIR": str(self.home)}
        os.mkfifo(self.home / "input")

    def stalled_receive(self, script: str) -> runner.Result:
        prefix = 'exec 7<>"$HOME/input"\nexec 0<&7\n'
        return run_script(prefix + script, options=('-eu',), env=self.env)

    def assert_lock_released(self) -> None:
        result = runner.run(["flock", "-n", str(self.root / "lock"), "true"], env=self.env)
        self.assertEqual(result.code, 0, result.stderr)

    def test_checkout_timeout_cleans_payload_holder_and_lock_without_eof(self) -> None:
        with patch.object(transfer, "SYNC_TIMEOUT", 0.2):
            script = transfer.checkout("~/work/demo", "a" * 40, lock_timeout=1, repo="demo")
        result = self.stalled_receive(script)
        self.assertEqual(result.code, 125, result.stderr)
        self.assertEqual(list(self.root.glob("sync.*")), [])
        self.assertFalse((self.root / "holder").exists())
        self.assertEqual(list((self.root / "queue").iterdir()), [])
        self.assertFalse((self.home / "work").exists())
        self.assert_lock_released()

    def test_hiboss_timeout_cleans_payload_and_lock_without_eof(self) -> None:
        with patch.object(ensure, "ENSURE_TIMEOUT", 0.2):
            receive = ensure.node_setup()
        script = 'set -eu\nexec 9>"$HOME/.rbox/lock"\n' + jobs.lock_script(1) + "\n" + receive
        result = self.stalled_receive(script)
        self.assertEqual(result.code, 124, result.stderr)
        self.assertEqual(set(self.home.iterdir()), {self.root, self.home / "input"})
        self.assert_lock_released()

    def bootstrap_tools(self) -> None:
        tools = self.home / "bin"
        tools.mkdir()
        bodies = {
            "id": 'if [ "$#" = 1 ]; then echo 0; else echo 1; fi\n',
            "getent": 'printf "builder:x:1:1::%s:/bin/bash\\n" "$HOME"\n',
            "chown": "exit 0\n",
            "runuser": 'shift 3\nexec "$@"\n',
        }
        for name, body in bodies.items():
            path = tools / name
            path.write_text("#!/bin/sh\n" + body)
            path.chmod(0o755)
        self.env["PATH"] = str(tools) + os.pathsep + self.env["PATH"]

    def test_streamed_bootstrap_releases_lock_before_stdin_eof(self) -> None:
        self.bootstrap_tools()
        box = config.parse_box({"name": "box-a"})
        with patch.object(ensure, "script", return_value=b"true\n"), \
                patch.object(admin, "SYSTEM_PATH", self.env["PATH"]):
            script = ensure.bootstrap(box, "stamp", True, lock_timeout=1).decode()
        (self.home / "bootstrap.sh").write_text(script)
        os.mkfifo(self.home / "output")
        harness = '''set -eu
exec 7<>"$HOME/input"
exec 6<>"$HOME/output"
bash -s <&7 >&6 &
child=$!
trap 'kill "$child"; wait "$child" || true' EXIT
cat "$HOME/bootstrap.sh" >&7
IFS= read -r line <&6
test "$line" = 'ensure complete'
flock -n "$HOME/.rbox/lock" true
'''
        result = run_script(harness, options=('-eu',), env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual((self.root / "stamp").read_text(), "stamp\n")


if __name__ == "__main__":
    unittest.main()
