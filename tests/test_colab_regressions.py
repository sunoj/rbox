# Live-test regressions exercised with local fake Colab, SSH and privilege boundaries.
# Covers read-only CLI allocation, command identity, output downloads and no replay.
import contextlib
import io
import unittest
from unittest.mock import patch
from pathlib import Path

from rbox import cli, reachability, recovery
from rbox.remote import Remote
from rbox.task_outputs.download import download
from rbox.tasks.model import Record, Spec
import colab_fakes
import test_colab


class ColabRegressionTests(unittest.TestCase):
    setUp = test_colab.ColabTests.setUp

    def test_read_only_fleet_commands_report_absence_without_allocation(self) -> None:
        for command in (cli.list_boxes, cli.status_boxes, cli.doctor):
            with self.subTest(command=command.__name__), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(command(), 0)
                self.assertIn("absent: no Colab runtime", out.getvalue())
        self.assertEqual(colab_fakes.calls(self.root, "ssh"), [])
        self.assertFalse(any("new" in row for row in colab_fakes.calls(self.root, "colab cli")))

    def test_execute_transfer_and_download_use_build_home(self) -> None:
        colab_fakes.runtime(self.box)
        home = self.root / "build-home"
        output = home / ".rbox/inbox/objects/task-id/outputs/manifest.json"
        output.parent.mkdir(parents=True)
        output.write_bytes(b"builder output")
        (self.root / "execute-shell").touch()
        remote = Remote(self.box, quiet=True)
        command = 'printf "%s:%s" "$USER" "$HOME"'
        expected = f"builder:{home}".encode()
        self.assertEqual(remote.execute(command).check().stdout, expected)
        self.assertEqual(remote.transfer(command).check().stdout, expected)
        destination = self.root / "download"
        spec = Spec("task-id", "box-e", "builder", "demo", "b" * 40,
                    ("true",), (), 1, "c" * 64, 0, 1)
        record = Record(spec, "d" * 64, "SUCCEEDED")
        download(remote, record, "manifest.json", destination, 100)
        self.assertEqual(destination.read_bytes(), b"builder output")
        self.assertEqual(len(colab_fakes.calls(self.root, "sudo")), 3)

    def test_absent_runtime_with_old_state_is_still_reported_absent(self) -> None:
        state = Remote(self.box).state
        state.data.update(identity=["old-runtime", ""], ensure_stamp="old")
        state.save()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.list_boxes(), 0)
        self.assertIn("absent: no Colab runtime", out.getvalue())
        self.assertFalse(any("new" in row for row in colab_fakes.calls(self.root, "colab cli")))

    def test_direct_reachability_probe_also_uses_build_user(self) -> None:
        colab_fakes.runtime(self.box)
        home = self.root / "build-home"
        home.mkdir()
        (self.root / "execute-shell").touch()
        remote = Remote(self.box, quiet=True)
        argv = remote.prepare()
        result = reachability.probe(remote, 'printf "%s" "$USER"', timeout=10, transport=argv)
        self.assertEqual(result.check().stdout, b"builder")
        self.assertTrue(result.started)

    def test_dead_master_failure_is_returned_and_next_call_recovers(self) -> None:
        colab_fakes.runtime(self.box)
        remote = Remote(self.box, quiet=True)
        for operation in (remote.execute, remote.transfer):
            (self.root / "die").touch()
            before = len(colab_fakes.calls(self.root, "ssh"))
            result = operation("cat", data=b"payload")
            self.assertEqual(result.code, 255)
            calls = colab_fakes.calls(self.root, "ssh")[before:]
            self.assertEqual(sum("-O" not in row and "-fN" not in row for row in calls), 1)
            self.assertEqual(operation("cat", data=b"next").check().stdout, b"next")

    def test_command_side_effect_is_not_replayed_after_transport_loss(self) -> None:
        colab_fakes.runtime(self.box)
        home = self.root / "build-home"
        home.mkdir()
        (self.root / "execute-shell").touch()
        remote = Remote(self.box, quiet=True)
        for operation in (remote.execute, remote.transfer):
            (self.root / "die").touch()
            self.assertEqual(operation("echo once >> effect").code, 255)
            self.assertEqual((home / "effect").read_text(), "once\n")
            (home / "effect").unlink()

    def test_only_remote_builds_command_argv_from_prepare(self) -> None:
        root = Path(__file__).resolve().parents[1] / "rbox"
        for path in root.rglob("*.py"):
            if path.name != "remote.py":
                self.assertNotIn("remote.prepare(", path.read_text(), str(path))

    def test_absent_recovery_and_bound_resume_never_allocate(self) -> None:
        from rbox.delivery.resume import deliver
        from rbox.tasks import client
        from rbox.colab import transport
        remote = Remote(self.box, quiet=True)
        with self.assertRaisesRegex(RuntimeError, "no Colab runtime; run rbox ensure box-e"):
            recovery.original_state(remote, "a" * 32)
        with self.assertRaisesRegex(RuntimeError, "no Colab runtime; run rbox ensure box-e"):
            transport.ssh_argv(self.box)
        spec = Spec("task-id", "box-e", "builder", "demo", "b" * 40,
                    ("true",), (), 1, "c" * 64, 0, 1)
        record = Record(spec, "d" * 64, "RUNNING", binding='["runtime-one", ""]')
        with patch.object(client, "journal") as journal:
            journal.return_value.get.return_value = record
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                deliver(spec.id, 10)
        for observation in (False, True):
            bound = client.remote_for(record, observation=observation)
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                bound.execute("true")
        self.assertFalse(any("new" in row for row in colab_fakes.calls(self.root, "colab cli")))
        self.assertEqual(colab_fakes.calls(self.root, "ssh"), [])
