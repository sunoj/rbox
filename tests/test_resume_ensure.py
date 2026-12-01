# Resume delivery regressions through the real transport and persistent task journal.
# Substitutes the runner with a fake remote; no real boxes or credentials are used.
import contextlib
import io
import json
import shlex
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_core
from rbox import cli, ensure, runner, transfer
from rbox.delivery.resume import heal_pending_reset
from rbox.state import State
from rbox.stamps.policy import identity
from rbox.tasks import client, snapshot
from rbox.tasks.files import digest, durable_write
from rbox.tasks.model import Spec

KEY = "a" * 32


class ResumeEnsureTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        self.expected = ensure.stamp(self.box)
        package = snapshot.task_directory(KEY) / "payload.tar.gz"
        durable_write(package, b"frozen fixture")
        spec = Spec(KEY, "box-a", "builder", "demo", "b" * 40, ("true",), (), 1,
                    self.expected, 0, 1)
        self.record = snapshot.journal().accept(spec, digest(package), "LOCAL_PENDING")
        state = State(self.box.name)
        state.contact(self.peers[0])
        state.ensured("old-stamp")
        self.actual = "old-stamp"
        self.bootstraps = 0
        self.uploads = 0
        self.existing = "MISSING"

    def fake_run(self, argv: list[str], **kwargs: object) -> runner.Result:
        command = argv[-1]
        if command == "--help":
            return runner.Result(0)
        if command == "cat /proc/sys/kernel/random/boot_id":
            return runner.Result(0, b"boot-a")
        if command.startswith("python3 -c"):
            operation = shlex.split(command)[3]
            if operation == "offset":
                return runner.Result(0, b'{"offset":0}')
            if operation == "chunk":
                return self.upload(argv, **kwargs)
            raw = {"id": KEY, "state": "MISSING"}
            if operation == "accept" or self.existing != "MISSING":
                raw = self.record.receipt()
                raw.update(state="QUEUED" if operation == "accept" else self.existing, command_exit=0)
            return runner.Result(0, json.dumps(raw).encode())
        if command == "bash -s 2>&1":
            self.assertFalse(snapshot.journal().get(KEY).delivery_attempted)
            self.assertIn(b"flock -w", kwargs["data"])
            self.bootstraps += 1
            self.actual = self.expected
            return runner.Result(0, b"ensure complete\n")
        if "stamp-writer.json" in command:
            if not self.actual:
                return runner.Result(3)
            record = {**identity(self.box), "stamp": "old-stamp"}
            return runner.Result(0, json.dumps(record).encode() + b"\n")
        return runner.Result(0, self.actual.encode())

    def upload(self, *args: object, **kwargs: object) -> runner.Result:
        self.uploads += 1
        if self.actual != self.expected:
            return runner.Result(1, stderr=b"stamp mismatch; run `rbox ensure box-a` explicitly")
        self.assertTrue(snapshot.journal().get(KEY).delivery_attempted)
        return runner.Result(0, json.dumps({"offset": len(kwargs["data"])}).encode())

    def resume(self) -> dict[str, object]:
        with patch("rbox.remote.status", return_value=self.peers), \
                patch.object(runner, "run", side_effect=self.fake_run), \
                patch.object(ensure, "prune_after_ensure"), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return client.resume(KEY)

    def test_reset_auto_ensures_before_uploading_original_payload(self) -> None:
        state = State(self.box.name)
        state.data["reset_pending"] = True
        state.save()
        self.actual = ""
        self.assertEqual(self.resume()["state"], "QUEUED")
        self.assertEqual((self.bootstraps, self.uploads), (1, 1))
        stored = snapshot.journal().get(KEY)
        self.assertEqual((stored.spec.head, stored.digest), (self.record.spec.head, self.record.digest))

    def test_owned_stale_stamp_auto_ensures(self) -> None:
        self.assertEqual(self.resume()["state"], "QUEUED")
        self.assertEqual((self.bootstraps, self.uploads), (1, 1))

    def absent_user_run(self, argv: list[str], **kwargs: object) -> runner.Result:
        if (argv[-1] != "--help" and not self.bootstraps
                and any(part.startswith("builder@") for part in argv)):
            return runner.Result(255, stderr=b"connection reset: build user absent")
        return ResumeEnsureTests.fake_run(self, argv, **kwargs)

    def test_reset_without_build_user_heals_before_first_user_command(self) -> None:
        state = State(self.box.name)
        state.data["reset_pending"] = True
        state.save()
        self.assert_absent_user_delivery()

    def test_changed_identity_without_build_user_heals_before_first_user_command(self) -> None:
        state = State(self.box.name)
        state.data["identity"] = ["old-node", "old-key"]
        state.save()
        self.assert_absent_user_delivery()

    def assert_absent_user_delivery(self) -> None:
        self.actual = ""
        with patch.object(self, "fake_run", side_effect=self.absent_user_run):
            self.assertEqual(self.resume()["state"], "QUEUED")
        self.assertEqual((self.bootstraps, self.uploads), (1, 1))
        stored = snapshot.journal().get(KEY)
        self.assertEqual((stored.spec.head, stored.digest), (self.record.spec.head, self.record.digest))

    def test_early_heal_preserves_custody_and_acceptance_guards(self) -> None:
        records = (
            replace(self.record, binding=json.dumps(self.peers[0].identity)),
            replace(self.record, delivery_attempted=True),
            replace(self.record, accept_sent=True),
            replace(self.record, state="QUEUED"),
        )
        for record in records:
            remote = client.remote_for(record)
            remote.state.data["reset_pending"] = True
            with self.subTest(record=record), patch.object(remote, "command_argv") as prepare, \
                    patch.object(remote, "heal") as heal:
                heal_pending_reset(remote, record)
            prepare.assert_not_called()
            heal.assert_not_called()

    def test_frozen_older_stamp_delivers_without_ensure(self) -> None:
        self.actual = self.record.spec.stamp
        with patch.object(ensure, "stamp", return_value="g" * 64):
            self.assertEqual(self.resume()["state"], "QUEUED")
        self.assertEqual((self.bootstraps, self.uploads), (0, 1))

    def test_changed_config_and_box_refuse_without_ensure(self) -> None:
        with patch.object(ensure, "stamp", return_value="g" * 64):
            with self.assertRaisesRegex(RuntimeError, f"task {KEY} was frozen under stamp"):
                self.resume()
        self.assertEqual((self.bootstraps, self.uploads), (0, 0))
        self.assertEqual(snapshot.journal().get(KEY).state, "LOCAL_PENDING")

    def test_resume_lock_timeout_defaults_to_60_and_retains_pending_with_holder(self) -> None:
        holder = "Lock holder: task " + "b" * 32 + "; PID 123; client host host-a; age 2s"
        for arguments, seconds in (([], 60), (["--lock-timeout", "1"], 1)):
            def locked(argv: list[str], **kwargs: object) -> runner.Result:
                if argv[-1] == "bash -s 2>&1":
                    self.assertIn(f"flock -w {seconds} 9".encode(), kwargs["data"])
                    return runner.Result(75, f"Box lock not acquired within {seconds} s\n{holder}\n".encode())
                return self.fake_run(argv, **kwargs)

            with self.subTest(seconds=seconds), patch("rbox.remote.status", return_value=self.peers), \
                    patch.object(runner, "run", side_effect=locked), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(cli.main(["resume", KEY, *arguments]), 75)
            self.assertIn(holder, output.getvalue())
            self.assertEqual(snapshot.journal().get(KEY).state, "LOCAL_PENDING")
            self.assertTrue(snapshot.journal().get(KEY).binding)
            self.assertFalse(snapshot.journal().get(KEY).delivery_attempted)
        self.assertEqual(self.uploads, 0)

    def test_invalid_resume_lock_timeout_never_contacts_remote(self) -> None:
        with patch.object(client, "remote_for") as remote, contextlib.redirect_stderr(io.StringIO()):
            for value in ("-1", "nan", "inf"):
                self.assertEqual(cli.main(["resume", KEY, "--lock-timeout", value]), 1)
        remote.assert_not_called()

    def test_foreign_or_missing_stamp_refuses_without_upload_or_bootstrap(self) -> None:
        for actual in ("foreign-stamp", ""):
            self.actual = actual
            with self.subTest(actual=actual), self.assertRaisesRegex(
                    RuntimeError, "different rbox/hiboss configuration.*") as caught:
                self.resume()
            self.assertIn("run `rbox ensure box-a` explicitly", str(caught.exception))
        self.assertEqual((self.bootstraps, self.uploads), (0, 0))

    def test_existing_task_reconciles_without_ensuring(self) -> None:
        self.existing = "SUCCEEDED"
        self.actual = "foreign-stamp"
        self.assertEqual(self.resume()["state"], "SUCCEEDED")
        self.assertEqual((self.bootstraps, self.uploads), (0, 0))

    def test_missing_original_generation_refuses_before_ensure(self) -> None:
        snapshot.journal().bind(KEY, json.dumps(self.peers[0].identity), "boot-b")
        with self.assertRaisesRegex(RuntimeError, "not rerun"):
            self.resume()
        self.assertEqual((self.bootstraps, self.uploads), (0, 0))

    def test_sync_checks_stamp_before_preparing_or_transferring_sources(self) -> None:
        remote = client.remote_for(self.record)
        original = self.fake_run

        def run(argv: list[str], **kwargs: object) -> runner.Result:
            if argv[0] == "git":
                values = {"--show-toplevel": str(self.root), "HEAD": "b" * 40,
                          "--git-common-dir": ".git"}
                return runner.Result(0, values.get(argv[-1], "").encode())
            return original(argv, **kwargs)

        for actual, automatic in (("old-stamp", True), ("foreign-stamp", False)):
            self.actual = actual
            with self.subTest(actual=actual), patch("rbox.remote.status", return_value=self.peers), \
                    patch.object(runner, "run", side_effect=run), \
                    patch.object(runner, "pipeline", return_value=runner.Result(0)), \
                    patch.object(transfer.submodules, "warn_uninitialized"), \
                    patch.object(transfer.submodules, "prepare") as prepare, \
                    patch.object(transfer, "prepare_bundle"), \
                    patch.object(transfer, "send_payload") as send, \
                    patch.object(ensure, "prune_after_ensure"), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                if automatic:
                    transfer.sync(remote, str(self.root))
                    self.assertEqual(self.actual, self.expected)
                    self.assertEqual(self.bootstraps, 1)
                    send.assert_called_once()
                else:
                    with self.assertRaisesRegex(RuntimeError, "run `rbox ensure box-a` explicitly"):
                        transfer.sync(remote, str(self.root))
                    prepare.assert_not_called()
                    send.assert_not_called()
