# Stamp writer attribution regression tests with local shell and fake remote results.
# Exercises the bootstrap footer and both mismatch paths without network access.
import contextlib
import io
import json
import os
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_core
from rbox import ensure, hiboss, runner
from rbox.remote import Remote
from rbox.stamps import policy


class StampWriterTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_bootstrap_writes_record_with_stamp(self) -> None:
        expected = ensure.stamp(self.box)
        home = self.root / "remote-home"
        (home / ".rbox").mkdir(parents=True)
        with patch.object(ensure.socket, "gethostname", return_value="host-a.example.ts.net"), patch.object(
                ensure.getpass, "getuser", return_value="operator"), patch.object(
                ensure, "SOURCE_REVISION", "b" * 40):
            payload = ensure.bootstrap(self.box, expected, True).decode()
        start = payload.rindex("printf '%s\\n' ", 0, payload.index('> "$HOME/.rbox/stamp-components.json.tmp"'))
        end = payload.index("echo 'ensure complete'", start)
        footer = ("set -eu\nchown() { :; }\nrbox_release() { :; }\n" + payload[start:end]).encode()
        result = runner.run(["bash", "-s"], data=footer, env={**os.environ, "HOME": str(home)})
        self.assertEqual(result.code, 0, result.stderr.decode())
        self.assertEqual((home / ".rbox/stamp").read_text().strip(), expected)
        record = json.loads((home / ".rbox/stamp-writer.json").read_text())
        self.assertEqual(record["stamp"], expected)
        self.assertEqual(record["version"], ensure.__version__)
        self.assertRegex(record["written_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertRegex(record["config_hash"], r"^[0-9a-f]{64}$")
        self.assertEqual(record["host"], "host-a")
        self.assertEqual(record["user"], "operator")
        self.assertEqual(record["revision"], "b" * 40)
        self.assertEqual(record["config_hash"], ensure.config_hash(self.box))
        self.assertEqual(set(record), {"stamp", "written_at", "host", "user",
                                       "version", "revision", "config_hash"})
        self.assertFalse((home / ".rbox/stamp-writer.json.tmp").exists())

    def test_foreign_stamp_names_writer_in_require_and_automatic_ensure(self) -> None:
        actual = "a" * 64
        record = json.dumps({
            "stamp": actual, "written_at": "2026-10-08T12:34:56Z",
            "host": "host-a", "user": "operator", "version": "0.1.0",
            "revision": "b" * 40, "config_hash": "c" * 64,
        }).encode()
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                remote = Remote(self.box)
                remote.automatic_ensure = automatic
                responses = [runner.Result(0, actual.encode()), runner.Result(0, record)]
                with patch.object(remote, "execute", side_effect=responses) as execute:
                    with self.assertRaisesRegex(RuntimeError, "different rbox/hiboss configuration") as error:
                        if automatic:
                            with patch.object(remote, "check_automatic"):
                                ensure.ensure(remote)
                        else:
                            ensure.require(remote)
                self.assertEqual(execute.call_count, 2)
                self.assertIn("stamp aaaaaaaaaaaa written by operator@host-a rbox 0.1.0 "
                              f"({'b' * 40}) at 2026-10-08T12:34:56Z, config {'c' * 12}",
                              str(error.exception))

    def test_healthy_mismatch_diagnostic_names_writer(self) -> None:
        remote = Remote(self.box)
        remote.state.ensured("old-stamp")
        record = json.dumps({
            "stamp": "old-stamp", "written_at": "2026-10-08T12:34:56Z",
            "host": "host-a", "user": "operator", "version": "0.1.0",
            "revision": "b" * 40, "config_hash": "c" * 64,
        }).encode()
        with patch.object(remote, "execute", side_effect=[
                runner.Result(0, b"old-stamp"), runner.Result(0, record),
                runner.Result(0, record), runner.Result(0, ensure.stamp(self.box).encode())]), \
                patch.object(remote, "heal"), \
                patch.object(policy, "identity", return_value=json.loads(record)):
            with contextlib.redirect_stderr(io.StringIO()) as output:
                ensure.require(remote)
        self.assertIn("rbox/bootstrap changed since last ensure", output.getvalue())
        self.assertIn(f"stamp old-stamp written by operator@host-a rbox 0.1.0 ({'b' * 40}) "
                      "at 2026-10-08T12:34:56Z, config cccccccccccc", output.getvalue())

    def test_missing_or_corrupt_writer_is_unknown(self) -> None:
        for response in (runner.Result(1), runner.Result(0, b"not-json"),
                         runner.Result(0, b'{"stamp":"another"}')):
            with self.subTest(response=response):
                remote = Remote(self.box)
                with patch.object(remote, "execute", side_effect=[
                        runner.Result(0, b"foreign"), response]):
                    with self.assertRaisesRegex(RuntimeError, "writer unknown \\(no record\\)"):
                        ensure.require(remote)

    def test_config_hash_tracks_box_entry_without_exposing_contents(self) -> None:
        original = ensure.config_hash(self.box)
        for changed in (replace(self.box, jobs=8), replace(self.box, tools={"rust": "nightly"}),
                        replace(self.box, scheduling=replace(self.box.scheduling, target_cap_gib=80)),
                        replace(self.box, hiboss=hiboss.Settings(
                            "https://example.ts.net", self.root / "node")),
                        replace(self.box, after_ensure=("secret-token",))):
            self.assertNotEqual(original, ensure.config_hash(changed))
        self.assertRegex(original, r"^[0-9a-f]{64}$")
        self.assertNotIn("secret-token", ensure.config_hash(
            replace(self.box, after_ensure=("secret-token",))))
        self.assertNotIn("192.0.2.1", ensure.config_hash(
            replace(self.box, after_ensure=("192.0.2.1",))))
