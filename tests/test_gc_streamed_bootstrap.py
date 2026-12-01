# Verify a live reclamation loop releases streamed bootstrap locks and transport pipes.
# Uses detached fixture workers, mocked privileged commands and temporary homes only.
from shell_support import run_script
import os
from unittest.mock import patch

from clean_support import CleanFixture
from gc_shell_support import alive, mock_gc
from rbox import admin, config, ensure, runner
from rbox.clean import timer
from shell_support import run_script

STAMP = "b" * 64


class GcStreamedBootstrapTests(CleanFixture):
    def setUp(self) -> None:
        super().setUp()
        mock_gc(self)
        self.box = config.parse_box({"name": "box-a", "tools": {}})
        for setting in (patch.object(admin, "SYSTEM_PATH", str(self.bin)),
                        patch.object(ensure, "script", side_effect=lambda box: timer.probe(box).encode()),
                        patch.object(ensure, "writer_script", return_value="")):
            setting.start()
            self.addCleanup(setting.stop)

    def bootstrap(self, force: bool) -> str:
        if not force:
            (self.root / "stamp").write_text(STAMP + "\n")
        return ensure.bootstrap(self.box, STAMP, force, lock_timeout=1).decode()

    def test_live_loop_does_not_hold_bootstrap_stdout_or_stderr_open(self) -> None:
        for force in (True, False):
            with self.subTest(force=force):
                result = runner.run(["/bin/bash", "-s"], data=self.bootstrap(force).encode(),
                                    env=self.env, timeout=60)
                self.assertEqual(result.code, 0, result.stderr)
                self.assertIn(b"ensure complete\n", result.stdout)
                self.assertTrue(alive(self))

    def test_live_loop_releases_box_lock_before_streamed_stdin_eof(self) -> None:
        os.mkfifo(self.home / "input")
        os.mkfifo(self.home / "output")
        for force in (True, False):
            with self.subTest(force=force):
                # Linux caps one argv string at 128 KiB; stream the script from a file.
                (self.home / "bootstrap.sh").write_text(self.bootstrap(force))
                harness = '''set -eu
exec 7<>"$HOME/input"
exec 6<>"$HOME/output"
/bin/bash -s <&7 >&6 &
child=$!
trap 'kill "$child"; wait "$child" || true' EXIT
cat "$HOME/bootstrap.sh" >&7
while IFS= read -r line <&6; do
    [[ "$line" != 'ensure complete' ]] || break
done
# The live loop's own reclamation pass may hold the box lock briefly.
exec 5>"$HOME/.rbox/lock"
flock -w 5 5
'''
                result = run_script(harness, options=('-eu',), env=self.env)
                self.assertEqual(result.code, 0, result.stderr)
                self.assertEqual((self.root / "stamp").read_text(), STAMP + "\n")
                self.assertTrue(alive(self))
