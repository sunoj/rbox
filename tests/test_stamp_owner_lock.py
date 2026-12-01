# Bootstrap ownership regressions with a deterministic stamp change at lock acquisition.
# Runs streamed shell against mocked privileged tools; no real box, config or timing race.
import contextlib
import io
import json
import os
import shutil
from dataclasses import replace
from unittest.mock import patch

from clean_support import CleanFixture
from rbox import admin, config, ensure, runner, stamps
from rbox.clean import timer
from rbox.remote import Remote
from rbox.state import State
from rbox.stamps.policy import identity


class StampOwnerLockTests(CleanFixture):
    def setUp(self) -> None:
        super().setUp()
        self.box = config.parse_box({"name": "box-a", "tools": {}})
        self.accepted = stamps.digest(ensure.components(replace(self.box, packages=("lld",))))
        self.changed = ensure.components(replace(self.box, packages=("git",)))
        self.actual = stamps.digest(self.changed)
        for name in ("mkdir", "touch", "env", "cut", "mv"):
            executable = shutil.which(name)
            assert executable is not None
            (self.bin / name).symlink_to(executable)
        self.tool("id", 'if [ "$#" = 1 ]; then echo 0; else echo 1; fi\n')
        self.tool("getent", 'printf "builder:x:1:1::%s:/bin/bash\\n" "$HOME"\n')
        self.tool("runuser", 'shift 3\nexec "$@"\n')
        self.tool("chown", 'touch "$HOME/chown-ran"\n')
        self.tool("flock", '''printf '%s\\n' locked > "$HOME/lock-acquired"
cat "$HOME/replacement-stamp" > "$HOME/.rbox/stamp"
cat "$HOME/replacement-components" > "$HOME/.rbox/stamp-components.json"
if [ -f "$HOME/replacement-writer" ]; then
    cat "$HOME/replacement-writer" > "$HOME/.rbox/stamp-writer.json"
fi
''')
        self.env["XDG_STATE_HOME"] = str(self.home / "state")
        for setting in (patch.dict(os.environ, self.env),
                        patch.object(admin, "SYSTEM_PATH", str(self.bin)),
                        patch.object(timer, "probe", return_value=":"),
                        patch.object(ensure, "script", return_value=b'touch "$HOME/bootstrap-ran"\n'),
                        patch.object(ensure, "writer_script", return_value='touch "$HOME/writer-ran"\n')):
            setting.start()
            self.addCleanup(setting.stop)

    def run_ensure(self, *, automatic: bool = True, force: bool = False,
                   reset: bool = False, changed: bool = True,
                   with_writer: bool = True) -> tuple[runner.Result, str]:
        (self.root / "stamp").write_text(self.accepted)
        (self.home / "replacement-stamp").write_text(self.actual if changed else self.accepted)
        (self.home / "replacement-components").write_text(json.dumps(self.changed))
        self.writer = {**identity(self.box), "stamp": self.accepted, "fixture": "original"}
        if with_writer:
            (self.root / "stamp-writer.json").write_text(json.dumps(self.writer))
        remote = Remote(self.box)
        remote.automatic_ensure = automatic
        remote.state.ensured(self.accepted)
        if reset:
            remote.state.data["reset_pending"] = True
            remote.state.save()
        results: list[runner.Result] = []

        def execute(command: str, *, data: bytes | None = None, **kwargs: object) -> runner.Result:
            if data is None:
                if "stamp-writer.json" in command:
                    return (runner.Result(0, json.dumps(self.writer).encode())
                            if with_writer else runner.Result(3))
                return runner.Result(0, self.accepted.encode())
            result = runner.run(["/bin/bash", "-s"], data=data, env=self.env)
            results.append(result)
            return result

        with patch.object(remote, "execute", side_effect=execute), \
                patch.object(remote, "check_automatic"), patch.object(ensure, "prune_after_ensure"), \
                patch.object(ensure, "run_after_ensure"), contextlib.redirect_stdout(io.StringIO()):
            try:
                ensure.ensure(remote, force=force)
            except RuntimeError as error:
                return results[0], str(error)
        return results[0], ""

    def test_stamp_changed_after_owner_check_aborts_before_any_install_or_publication(self) -> None:
        for automatic in (True, False):
            with self.subTest(automatic=automatic):
                result, message = self.run_ensure(automatic=automatic)
                self.assertEqual(result.code, 1, result.stderr)
                self.assertIn("differs: packages", message)
                self.assertIn(ensure.stamp(self.box)[:12], message)
                self.assertIn(self.actual[:12], message)
                self.assertIn("rbox ensure box-a", message)
                self.assertEqual((self.root / "stamp").read_text().strip(), self.actual)
                self.assertEqual(json.loads((self.root / "stamp-components.json").read_text()), self.changed)
                self.assertEqual(json.loads((self.root / "stamp-writer.json").read_text()), self.writer)
                self.assertEqual(State(self.box.name).data["ensure_stamp"], self.accepted)
                for name in ("bootstrap-ran", "writer-ran", "chown-ran"):
                    self.assertFalse((self.home / name).exists(), name)

    def test_same_configuration_installed_while_waiting_proceeds_as_noop(self) -> None:
        self.changed = ensure.components(self.box)
        self.actual = stamps.digest(self.changed)
        for automatic in (True, False):
            with self.subTest(automatic=automatic):
                result, message = self.run_ensure(automatic=automatic)
                self.assertEqual(result.code, 0, result.stderr)
                self.assertEqual(message, "")
                self.assertTrue((self.home / "lock-acquired").exists())
                self.assertIn(b"already ensured (no-op)", result.stdout)
                self.assertEqual((self.root / "stamp").read_text().strip(), self.actual)
                self.assertEqual(json.loads((self.root / "stamp-components.json").read_text()), self.changed)
                self.assertEqual(json.loads((self.root / "stamp-writer.json").read_text()), self.writer)
                self.assertEqual(State(self.box.name).data["ensure_stamp"], self.actual)
                for name in ("bootstrap-ran", "writer-ran"):
                    self.assertFalse((self.home / name).exists(), name)

    def test_unchanged_stamp_and_force_or_reset_allow_bootstrap(self) -> None:
        for options in ({"changed": False}, {"force": True, "changed": False},
                        {"force": True, "automatic": False}, {"reset": True, "changed": False}):
            with self.subTest(options=options):
                result, message = self.run_ensure(**options)
                self.assertEqual(result.code, 0, result.stderr)
                self.assertEqual(message, "")
                self.assertEqual((self.root / "stamp").read_text().strip(), ensure.stamp(self.box))
                self.assertTrue((self.home / "bootstrap-ran").exists())

    def test_reset_refuses_new_foreign_writer_under_lock_even_with_same_stamp(self) -> None:
        replacement = {**identity(self.box), "host": "host-b", "stamp": self.accepted,
                       "written_at": "2099-01-01T00:00:00Z"}
        (self.home / "replacement-writer").write_text(json.dumps(replacement))
        result, message = self.run_ensure(reset=True, changed=False)
        self.assertEqual(result.code, 1, result.stderr)
        self.assertIn("Foreign stamp writer", message)
        self.assertEqual(json.loads((self.root / "stamp-writer.json").read_text()), replacement)
        self.assertEqual((self.root / "stamp").read_text().strip(), self.accepted)
        self.assertFalse((self.home / "bootstrap-ran").exists())
        self.assertTrue(State(self.box.name).data["reset_pending"])

    def test_reset_absent_writer_allows_bootstrap_under_lock(self) -> None:
        result, message = self.run_ensure(reset=True, with_writer=False)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(message, "")
        self.assertTrue((self.home / "bootstrap-ran").exists())
        self.assertEqual((self.root / "stamp").read_text().strip(), ensure.stamp(self.box))

    def test_reset_absent_writer_refuses_record_appearing_while_waiting(self) -> None:
        foreign = {**identity(self.box), "host": "host-b", "stamp": self.accepted,
                   "written_at": "2000-01-01T00:00:00Z"}
        for raw in (json.dumps(foreign), "broken", "", "{}"):
            with self.subTest(raw=raw):
                (self.root / "stamp-writer.json").unlink(missing_ok=True)
                (self.home / "replacement-writer").write_text(raw)
                result, message = self.run_ensure(reset=True, changed=False, with_writer=False)
                self.assertEqual(result.code, 1, result.stderr)
                self.assertIn("Foreign stamp writer", message)
                self.assertEqual((self.root / "stamp-writer.json").read_text(), raw)
                self.assertEqual((self.root / "stamp").read_text().strip(), self.accepted)
                self.assertFalse((self.home / "bootstrap-ran").exists())
