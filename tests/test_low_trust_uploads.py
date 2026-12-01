# Low-trust upload admission, exact payload scans and shallow snapshot regressions.
# Uses disposable Git repositories, fake transport and a substituted credential scanner.
import argparse
import contextlib
import io
import json
import os
import tarfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from rbox import exec_command, jobs, runner, scheduling, submodules, transfer, trust
from rbox.config import Box, BoxName
from rbox.low_trust_delivery import scan_package
from rbox.remote import Remote
from rbox.tasks import snapshot
import test_sync_history
import test_submodules
import test_task_client


class UploadTests(unittest.TestCase):
    git = test_sync_history.SyncHistoryTests.git

    def setUp(self) -> None:
        test_sync_history.SyncHistoryTests.setUp(self)
        environment = patch.dict(os.environ, {"HOME": str(self.root),
                                  "XDG_STATE_HOME": str(self.root / "state")})
        environment.start()
        self.addCleanup(environment.stop)
        self.box = Box(BoxName("box-c"), trust="low", repos=("source",), env_allow=("CI",))
        self.remote = Remote(self.box)

    def test_sync_admission_precedes_freezing_or_remote_contact(self) -> None:
        for box, untracked in ((replace(self.box, repos=("other",)), False), (self.box, True)):
            with self.subTest(untracked=untracked), patch.object(
                transfer, "require"
            ) as require, patch.object(
                transfer, "prepare_bundle"
            ) as freeze, self.assertRaises(ValueError):
                transfer.sync(Remote(box), str(self.source), untracked=untracked)
            require.assert_not_called()
            freeze.assert_not_called()

    def test_exec_admission_refuses_environment_before_sync_payload(self) -> None:
        args = argparse.Namespace(cache_ttl=None, jobs=None, env=["TOKEN=fixture"], lock_timeout=0,
                                  timeout=10, local=str(self.source), to=None, untracked=False)
        with patch.object(transfer, "require") as require, patch.object(jobs, "start") as launch:
            with self.assertRaisesRegex(ValueError, "env_allow"):
                exec_command.execute(args, self.remote, ["true"])
        require.assert_not_called()
        launch.assert_not_called()

    def test_sync_always_sends_one_commit_even_full_or_matching_remote(self) -> None:
        for full in (False, True):
            with self.subTest(full=full), patch.object(
                self.remote, "execute", return_value=runner.Result(0, self.head.encode())
            ) as execute:
                transfer.prepare_bundle(self.remote, self.source, "~/tree", self.head,
                                        self.payload, full=full)
            execute.assert_not_called()
            scan = self.root / f"scan-{full}"
            scan.mkdir()
            trust.expand(self.payload / "checkout.bundle", scan / "tree")
            self.assertEqual((scan / "tree/file").read_text(), "third")
            self.assertTrue((self.payload / "shallow").read_bytes())
            self.assertNotIn("first", (scan / "tree.commit").read_text())

    def test_sync_scan_sees_exact_payload_and_prevents_upload(self) -> None:
        def refuse(box: Box, checkout: Path, payload: Path, command: list[str], env: list[str]) -> None:
            self.assertEqual(checkout, self.source.resolve())
            self.assertTrue((payload / "checkout.bundle").is_file())
            self.assertTrue((payload / "work.patch").is_file())
            self.assertEqual((command, env), (["true"], ["CI=1"]))
            raise ValueError("scan refused")
        with patch.object(transfer, "require"), patch.object(trust, "scan", side_effect=refuse), patch.object(
            transfer, "send_payload"
        ) as send, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "scan refused"):
                transfer.sync(self.remote, str(self.source), command=["true"], env=["CI=1"])
        send.assert_not_called()

    def test_retry_rebuilds_shallow_and_scans_each_payload(self) -> None:
        transfer.prepare_bundle(self.remote, self.source, "~/tree", self.head, self.payload)
        with patch.object(trust, "scan") as scan, patch.object(
            transfer, "send_payload",
            side_effect=[RuntimeError("Repository lacks these prerequisite commits:"), None]
        ) as send, contextlib.redirect_stderr(io.StringIO()):
            transfer.send_with_retry(self.remote, self.source, "~/tree", self.head,
                                     self.payload, 0, repo="source", full=False)
        self.assertEqual(scan.call_count, 2)
        self.assertEqual(send.call_count, 2)
        target = self.root / "retry-tree"
        trust.expand(self.payload / "checkout.bundle", target)
        self.assertEqual((target / "file").read_text(), "third")

    def test_submit_admission_precedes_freeze(self) -> None:
        for box, env, untracked in ((replace(self.box, repos=("other",)), [], False),
                                    (self.box, ["TOKEN=fixture"], False), (self.box, [], True)):
            with self.subTest(env=env, untracked=untracked), patch.object(
                snapshot, "freeze_inputs"
            ) as freeze, self.assertRaises(ValueError):
                snapshot.create(box, str(self.source), ["true"], env=env,
                                jobs_count=None, untracked=untracked)
            freeze.assert_not_called()

    def test_submit_has_no_callback_and_delivery_rescans_archive(self) -> None:
        with patch.object(snapshot.ensure, "components", return_value={}), patch.object(
            snapshot.protocol, "freeze", side_effect=AssertionError("callback frozen")
        ), patch.object(trust, "scan") as scan:
            key = snapshot.create(self.box, str(self.source), ["true"], env=["CI=1"],
                                  jobs_count=None, untracked=False)
        self.assertEqual(scan.call_count, 1)
        package = snapshot.task_directory(key) / "payload.tar"
        with tarfile.open(package) as archive:
            self.assertNotIn("callback.json", archive.getnames())
            self.assertIn("input/checkout.bundle", archive.getnames())
            self.assertNotIn("scan-checkout", archive.getnames())
        record = snapshot.journal().get(key)
        def inspect(box: Box, checkout: Path, payload: Path, command: tuple[str, ...],
                    env: tuple[str, ...]) -> None:
            self.assertEqual(checkout, self.source.resolve())
            self.assertTrue((payload / "input/checkout.bundle").is_file())
            self.assertTrue((payload / "spec.json").is_file())
            self.assertEqual((command, env), (("true",), ("CI=1",)))
        with patch.object(trust, "scan", side_effect=inspect) as rescan:
            scan_package(self.box, record, package)
        rescan.assert_called_once()
        with self.assertRaisesRegex(ValueError, "repos list"):
            scan_package(replace(self.box, repos=("other",)), record, package)

    def test_scanner_receives_trees_patches_commit_and_command(self) -> None:
        snapshot.bundle(self.source, self.payload, self.head)
        (self.payload / "work.patch").write_text("fixture patch")
        real_run = runner.run
        def run(argv: list[str], **kwargs: object) -> runner.Result:
            if argv[0] != "fixture-guard":
                return real_run(argv, **kwargs)
            root = Path(argv[2])
            self.assertEqual((root / "checkout.bundle.tree/file").read_text(), "third")
            self.assertIn("third", (root / "checkout.bundle.tree.commit").read_text())
            self.assertEqual((root / "work.patch").read_text(), "fixture patch")
            self.assertIn("CI=1", (root / "command.json").read_text())
            return runner.Result(1, b"fixture-rule/file:1")
        with patch.object(trust, "guard", return_value="fixture-guard"), patch.object(
            runner, "run", side_effect=run
        ):
            with self.assertRaisesRegex(ValueError, "found possible credentials"):
                trust.scan(self.box, self.source, self.payload, ["true"], ["CI=1"])

    def test_scanner_failure_refuses_upload(self) -> None:
        for code in (1, 2):
            with self.subTest(code=code), patch.object(
                trust, "guard", return_value="fixture-guard"
            ), patch.object(
                trust, "materialize"
            ), patch.object(runner, "run", return_value=runner.Result(code)):
                with self.assertRaisesRegex(ValueError, "nothing uploaded"):
                    trust.scan(self.box, self.source, self.payload, [], [])


class SubmoduleUploadTests(unittest.TestCase):
    git = test_submodules.SubmoduleTests.git
    repository = test_submodules.SubmoduleTests.repository
    commit = test_submodules.SubmoduleTests.commit
    add_submodule = test_submodules.SubmoduleTests.add_submodule
    setUp = test_submodules.SubmoduleTests.setUp

    def test_low_trust_recursive_submodules_are_always_shallow(self) -> None:
        self.remote.box = replace(self.box, trust="low", repos=("source",))
        for full in (False, True):
            payload_root = self.payload / str(full)
            payload_root.mkdir()
            with self.subTest(full=full), patch.object(
                self.remote, "execute", return_value=runner.Result(0, "\n".join(self.heads).encode())
            ) as execute:
                submodules.prepare(self.remote, self.source, "~/tree", payload_root, full=full)
            execute.assert_not_called()
            for index, path in enumerate(self.paths):
                payload = payload_root / "sub" / str(index)
                target = self.root / f"tree-{full}-{index}"
                trust.expand(payload / "checkout.bundle", target)
                self.assertEqual((target / "file").read_bytes(), (self.source / path / "file").read_bytes())
                self.assertTrue((payload / "shallow").read_bytes())


class DeliveryScanTests(unittest.TestCase):
    setUp = test_task_client.TaskClientTests.setUp

    def test_delivery_scan_refusal_precedes_payload_upload(self) -> None:
        from rbox.tasks import client
        self.remote.execute.side_effect = [runner.Result(0, b"boot-a"),
                                          runner.Result(0, json.dumps(
                                              {"id": self.record.spec.id, "state": "MISSING"}).encode()),
                                          runner.Result(0, self.record.spec.stamp.encode())]
        with patch.object(client, "remote_for", return_value=self.remote), patch(
            "rbox.low_trust_delivery.scan_package", side_effect=ValueError("scan refused")
        ) as scan, patch("rbox.delivery.selection.deliver_payload") as upload:
            with self.assertRaisesRegex(ValueError, "scan refused"):
                client.resume(self.record.spec.id)
        scan.assert_called_once()
        upload.assert_not_called()

    def test_low_trust_delivery_never_sends_a_delta(self) -> None:
        from rbox.delivery import selection
        self.remote.box = replace(self.box, trust="low", repos=("demo",))
        package = snapshot.task_directory(self.record.spec.id) / "payload.tar"
        with patch.object(selection, "candidates", side_effect=AssertionError("delta selected")), patch.object(
            selection.upload, "upload", return_value=None
        ) as upload, contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(selection.deliver_payload(self.remote, self.record, package, []))
        upload.assert_called_once_with(self.remote, self.record, package)
