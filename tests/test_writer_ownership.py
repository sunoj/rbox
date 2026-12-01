# Writer ownership regressions across clients sharing one local state directory.
# Exercises real ownership checks and confined record writes without privileged tools.
import json
import os
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_core
from rbox import admin, ensure, runner, scheduling
from rbox.remote import Remote
from rbox.state import State
from rbox.scheduling import records
from rbox.stamps import policy


class WriterOwnershipTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_shared_state_cannot_authorize_other_config_or_revision(self) -> None:
        actual = "a" * 64
        writer = {"stamp": actual, "host": ensure.socket.gethostname().split(".", 1)[0],
                  "user": ensure.getpass.getuser(), "config_hash": ensure.config_hash(self.box),
                  "revision": "b" * 40, "version": ensure.__version__,
                  "written_at": "2026-10-08T12:34:56Z"}
        other = replace(self.box, jobs=8)
        cases = ((other, self.box, "b" * 40, "b" * 40),
                 (self.box, other, "b" * 40, "b" * 40),
                 (self.box, self.box, "c" * 40, "b" * 40),
                 (self.box, self.box, "b" * 40, "c" * 40))
        for box, written_box, revision, written_revision in cases:
            writer.update(config_hash=ensure.config_hash(written_box), revision=written_revision)
            with self.subTest(box=box, revision=revision, written_revision=written_revision):
                remote = Remote(box)
                remote.state.ensured(actual)
                with patch.object(ensure, "SOURCE_REVISION", revision), patch.object(
                        remote, "execute", return_value=runner.Result(0, json.dumps(writer).encode())):
                    with self.assertRaisesRegex(RuntimeError, "explicitly"):
                        ensure.check_stamp_owner(remote, actual, "d" * 64)
                    self.assertIn("FOREIGN STAMP", policy.readiness(remote, actual, "d" * 64))

    def test_reset_refuses_foreign_writer_before_or_after_client_detection(self) -> None:
        remote = Remote(self.box)
        writer = {**policy.identity(self.box), "host": "host-b", "stamp": "a" * 64,
                  "written_at": "2026-10-08T12:34:56Z"}
        for detection in (1, 4102444800):
            remote.state.data.update(reset_pending=True, reset_detected_at=detection)
            with self.subTest(detection=detection), patch.object(
                    remote, "execute", return_value=runner.Result(0, json.dumps(writer).encode())):
                with self.assertRaisesRegex(RuntimeError, "explicitly"):
                    ensure.check_stamp_owner(remote, "a" * 64, "d" * 64)

    def test_legacy_reset_refuses_present_foreign_old_or_corrupt_records(self) -> None:
        remote = Remote(self.box)
        remote.state.data["reset_pending"] = True
        foreign = {**policy.identity(self.box), "host": "host-b", "stamp": "a" * 64}
        old = {"host": "host-a", "user": "operator", "stamp": "a" * 64}
        for raw in (json.dumps(foreign).encode(), json.dumps(old).encode(), b"broken", b"", b"null"):
            with self.subTest(raw=raw), patch.object(remote, "execute", return_value=runner.Result(0, raw)):
                with self.assertRaisesRegex(RuntimeError, "explicitly"):
                    ensure.check_stamp_owner(remote, "a" * 64, "d" * 64)
                self.assertIn("FOREIGN STAMP", policy.readiness(remote, "a" * 64, "d" * 64))

    def test_late_reset_detection_refuses_other_client_even_with_matching_stamp(self) -> None:
        actual = "a" * 64
        state = State(self.box.name)
        state.contact(self.peers[0])
        state.ensured(actual)
        replacement = replace(self.peers[0], identity=("replacement", "nodekey:replacement"))
        writer = {**policy.identity(self.box), "host": "host-b", "stamp": actual,
                  "written_at": "2000-01-01T00:00:00Z"}
        self.assertTrue(state.detect(replacement))
        remote = Remote(self.box)
        with patch.object(remote, "execute", return_value=runner.Result(0, json.dumps(writer).encode())):
            with self.assertRaisesRegex(RuntimeError, "explicitly"):
                ensure.check_stamp_owner(remote, actual, actual)

    def test_reset_allows_only_absent_or_owned_record(self) -> None:
        remote = Remote(self.box)
        remote.state.data["reset_pending"] = True
        writer = {**policy.identity(self.box), "stamp": "a" * 64}
        for result in (runner.Result(3), runner.Result(0, json.dumps(writer).encode())):
            with self.subTest(result=result), patch.object(remote, "execute", return_value=result):
                ensure.check_stamp_owner(remote, "a" * 64, "d" * 64)
                self.assertEqual(policy.readiness(remote, "a" * 64, "d" * 64),
                                 "RESET: auto-ensure on next use")

    def test_writer_reader_distinguishes_absent_from_invalid_files(self) -> None:
        root = self.root / ".rbox"
        root.mkdir()
        path = root / "stamp-writer.json"
        remote = Remote(self.box)

        def execute(command: str, **kwargs: object) -> runner.Result:
            return runner.run(["/bin/bash", "-c", command])

        with patch.object(remote, "execute", side_effect=execute):
            self.assertIsNone(policy.writer(remote))
            components = {**ensure.components(self.box), "packages": "f" * 12}
            (root / "stamp-components.json").write_text(json.dumps(components))
            self.assertIn("differs: packages", ensure.writer_detail(remote, "a" * 64))
            for raw in ("", "broken", "null", "[]", "{}"):
                path.write_text(raw)
                self.assertEqual(policy.writer(remote), {})
            path.unlink()
            path.symlink_to(root / "missing")
            self.assertEqual(policy.writer(remote), {})

    def test_holder_temporary_symlink_never_truncates_target(self) -> None:
        root = self.root / "records"
        root.mkdir()
        target = self.root / "protected"
        target.write_text("original")
        (root / f"holder.{os.getpid()}.tmp").symlink_to(target)
        with self.assertRaises(OSError):
            records.write(root, root / "holder", {"job": "fixture"})
        self.assertEqual(target.read_text(), "original")

    def test_ensure_holder_record_runs_through_build_user_boundary(self) -> None:
        executable = self.root / "runuser"
        executable.write_text('#!/bin/sh\n# Fixture build-user boundary.\n'
                              'test "$1" = -u && test "$2" = builder && test "$3" = -- || exit 1\n'
                              'echo builder > "$HOME/writer-user"\nshift 3\nexec "$@"\n')
        executable.chmod(0o700)
        (self.root / ".rbox").mkdir()
        with patch.dict(os.environ, {admin.OVERRIDE: str(self.root)}):
            source = scheduling.record_tool("builder")
        source += scheduling.record_command("register", "holder", "ensure-" + "a" * 32, "-")
        result = runner.run(["bash", "-s"], data=(source + ' "$$" host-a\n').encode())
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual((self.root / "writer-user").read_text().strip(), "builder")
        holder = self.root / ".rbox/holder"
        self.assertEqual(holder.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(holder.read_text())["client_host"], "host-a")
